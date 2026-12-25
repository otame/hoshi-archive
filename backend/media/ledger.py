"""Episode version ledger stored in media/operations.sqlite3 alongside writes and published."""

import json
import re
import sqlite3
import threading
import time
import unicodedata
import uuid
from collections import ChainMap, OrderedDict
from collections.abc import Mapping, Sequence
from itertools import batched
from pathlib import Path, PurePosixPath
from typing import NamedTuple

from ..db import TRANSFER, TRANSFER_DEMO, change_stamp, connect, operations_path
from ..storage import json_dict
from .core import token
from .subtitles import database

SOURCE_TIERS = {"tv": 0, "dvd": 1, "web": 1, "bdrip": 2, "remux": 3}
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
_CAM_RE = re.compile(
    r"(?<![a-z0-9])(?:hd[- .]?cam|cam[- .]?rip|hd[- .]?ts|telesync|telecine|ts[- .]?rip|tc[- .]?rip)(?![a-z0-9])"
    r"|[\[【(]\s*cam\s*[\]】)]"
    r"|枪版|槍版|抢先版|搶先版|屏摄|屏攝|盗摄|盜攝|偷拍|影院拍摄|影院拍攝",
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
# "DVD order" names an episode order, not a source.
_DVD_RE = re.compile(
    r"(?<![a-z0-9])(?:R\d[A-Z]{0,2}[- .]?)?DVD(?:[- .]?(?:Rip|Remux|ISO|R|5|9))?(?![a-z0-9])(?![- .]*order)",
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
    r"^(?:BD|BDRip|BD-Rip|Blu[- .]?ray(?:\s*Rip)?|Remux|BDRemux|BDMV|BDISO|BD-Box|"
    r"DVD|DVDRip|DVD-Rip|DVDRemux|DVD-Remux|DVDISO|DVD-ISO|DVD-Box|"
    r"WEB|WEB[- .]?DL|WEBRip|TVRip|HDTV)"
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
    key = str(tier or "").lower()
    if key in {"dvdrip", "dvdremux", "dvdiso"}:
        key = "dvd"
    return SOURCE_TIERS.get(key, -1)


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
    cid = str(collection_id)
    return library_versions_by_collection(data_dir, [cid])[cid]


def library_versions_by_collection(data_dir, cids):
    found = {cid: {} for cid in cids}
    if not found:
        return found
    with database(data_dir) as db:
        for chunk in batched(found, 400, strict=False):
            marks = ",".join("?" for _ in chunk)
            for r in db.execute(
                f"""SELECT collection, item, tier, created FROM replaced
                    WHERE collection IN ({marks}) AND item NOT LIKE 'extra:%'""",
                chunk,
            ):
                found[r["collection"]][r["item"]] = {
                    "id": "",
                    "target": r["item"],
                    "tier": r["tier"] or "bdrip",
                    "revision": 1,
                    "release_group": "",
                    "state": "replaced",
                    "created": r["created"],
                }
            # 同一集同时有替换记录和现役版本时，以现役版本为准。
            for r in db.execute(
                f"SELECT * FROM episode_versions WHERE collection IN ({marks}) AND state='installed'",
                chunk,
            ):
                found[r["collection"]][r["target"]] = _row_to_dict(r)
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


def normalize_source_tier(tier) -> str:
    """Collapse raw release tiers into unified library categories: bd / dvd / web / mixed / unknown."""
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
    if value in {"dvd", "dvdrip", "dvdremux", "dvdiso"}:
        return "dvd"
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
    # 0. Cam / telesync rips never count as BD or official WEB even if tagged 1080p or FLAC.
    if _CAM_RE.search(body):
        return "unknown", "none"
    # 1. Explicit strong markers (safe for RSS filtering, v2 swap gating, and workflow tiering).
    if _DISC_RE.search(body) or (
        _BLU_RAY_TOKEN_RE.search(body) and _ISO_TOKEN_RE.search(body)
    ):
        return "disc", "explicit"
    if _EXPLICIT_WEB_RE.search(body):
        return "web", "explicit"
    # A DVD says so itself; FLAC or a BD group's name must not turn it into a BD.
    if _DVD_RE.search(body) and not _BLU_RAY_TOKEN_RE.search(body):
        return "dvd", "explicit"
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
    """Classify a single release title or path segment into disc / bd / dvd / web / unknown.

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
    """Inspect filename and release folder segments independently (disc/bd/dvd/web/unknown)."""
    return _inspect_path_evidence(
        text,
        roots=roots,
        allow_parent=allow_parent,
        allow_grandparent=allow_grandparent,
        explicit_only=explicit_only,
    )[0]


def is_dvd_source(text, *, roots=()) -> bool:
    """The name says DVD: neither BD nor WEB, whatever its codec or group suggests."""
    return _inspect_path_source(text, roots=roots, explicit_only=True) == "dvd"


def has_bd_or_disc_source(text, *, roots=()) -> bool:
    """Return True when a title or path carries an explicit BD, Remux, or disc marker."""
    return _inspect_path_evidence(text, roots=roots, explicit_only=True)[0] in {
        "bd",
        "disc",
    }


def classify_source_text(
    text, *, roots=(), allow_parent=True, allow_grandparent=True, explicit_only=False
) -> str:
    """Classify a release title or media file path into bd / dvd / web / unknown without cross-segment leaks."""
    kind = _inspect_path_source(
        text,
        roots=roots,
        allow_parent=allow_parent,
        allow_grandparent=allow_grandparent,
        explicit_only=explicit_only,
    )
    return kind if kind in {"bd", "dvd", "web"} else "unknown"


def summarize_tier(tiers) -> str | None:
    """Summarize published episode tiers into bd / dvd / web / mixed / unknown / None."""
    normalized = [normalize_source_tier(t) for t in tiers if t is not None]
    if not normalized:
        return None
    if "mixed" in normalized:
        return "mixed"
    known = {t for t in normalized if t in {"bd", "dvd", "web"}}
    if len(known) > 1:
        return "mixed"
    if len(known) == 1:
        return next(iter(known))
    return "unknown"


def _load_transfer_metadata(data_dir, transfer_ids: set[str]) -> dict[str, dict]:
    """Read transfer title/tier metadata from existing transfer SQLite databases without creating files."""
    if not transfer_ids or not data_dir:
        return {}
    folder = Path(data_dir)
    found: dict[str, dict] = {}
    tids = sorted(transfer_ids)
    for name in (TRANSFER, TRANSFER_DEMO):
        path = folder / name
        if not path.is_file():
            continue
        conn = None
        try:
            conn = connect(path, timeout=5)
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


class _LedgerEvidence(NamedTuple):
    """操作库里与片源判定有关的记录，都按片单 ID 分组。"""

    installed: dict[str, dict[str, dict]]  # 片单 -> 集 -> 当前已入库版本
    proofs: dict[str, list[tuple[str, dict]]]  # 片单 -> [(传输 ID, 入库回执)]
    # Episodes a BD release replaced no longer count for the collection that lost them.
    replaced: dict[str, set[str]]


class _TierContext(NamedTuple):
    """判定一个片单各集片源时共用的片单级信息。"""

    kind: str
    roots: list[str]
    transfers_by_id: Mapping[str, dict]
    proofs: Sequence[tuple[str, dict]]


def _source_proof(row) -> tuple[str, dict] | None:
    """把一条 source-proof 请求记录解析成 (传输 ID, 回执)；ID 为空或回执不是对象时不算。"""
    tid = str(row["id"])[len("source-proof:") :]
    if not tid:
        return None
    payload = json_dict(row["result"])
    return (tid, payload) if payload else None


#: 整个片库的入库账本：操作库路径 → (变更记号, 片单, 账本)。结果只读，各次请求共用。
_evidence = OrderedDict()
_evidence_lock = threading.Lock()


def load_ledger_evidence(data_dir, cids) -> _LedgerEvidence:
    """读出这些片单的被替换集、已入库版本和入库回执；操作库不存在时全空。只读，不要改。

    片库页每隔几秒要全部片单的账本，操作库没有新的提交时用上次读到的。"""
    ops_path = operations_path(data_dir)
    if not cids or not ops_path.is_file():
        return _LedgerEvidence({}, {}, {})
    if len(cids) == 1:
        return _read_ledger_evidence(data_dir, cids)
    seen, wanted = change_stamp(ops_path), frozenset(cids)
    with _evidence_lock:
        last, held, evidence = _evidence.get(ops_path, (None, None, None))
        if seen is not None and seen == last and held == wanted:
            _evidence.move_to_end(ops_path)
            return evidence
    evidence = _read_ledger_evidence(data_dir, cids)
    with _evidence_lock:
        _evidence[ops_path] = (seen, wanted, evidence)
        _evidence.move_to_end(ops_path)
        while len(_evidence) > 4:
            _evidence.popitem(last=False)
    return evidence


def _read_ledger_evidence(data_dir, cids):
    """按 400 个一批查。"""
    evidence = _LedgerEvidence({}, {}, {})
    with database(data_dir) as db:
        for chunk in batched(cids, 400, strict=False):
            placeholders = ",".join("?" for _ in chunk)
            for r in db.execute(
                f"""SELECT collection, item FROM replaced
                    WHERE collection IN ({placeholders}) AND item NOT LIKE 'extra:%'""",
                chunk,
            ):
                evidence.replaced.setdefault(str(r["collection"]), set()).add(
                    str(r["item"])
                )
            rows = db.execute(
                f"""SELECT collection, target, tier, source, dest, transfer_id, release_group
                    FROM episode_versions
                    WHERE state='installed' AND collection IN ({placeholders})""",
                chunk,
            ).fetchall()
            for r in rows:
                evidence.installed.setdefault(str(r["collection"]), {})[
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
                proof = _source_proof(pr)
                if proof:
                    evidence.proofs.setdefault(str(pr["collection"]), []).append(proof)
    return evidence


def _report_transfers(report) -> dict[str, dict]:
    """报告里记录的传输，按传输 ID 索引。"""
    return {
        str(t["id"]): t
        for t in (report.get("transfers") or [])
        if isinstance(t, dict) and t.get("id")
    }


def _referenced_transfer_ids(report, installed_map, proofs):
    """片单的已入库版本、入库回执和报告行引用的传输 ID，可能为空或重复。"""
    for ev in installed_map.values():
        yield str(ev.get("transfer_id") or "").strip()
    for tid, _ in proofs:
        yield tid
    for r in report.get("rows") or []:
        if isinstance(r, dict):
            yield str(r.get("transfer_id") or "").strip()


def _parse_reports(cols, evidence: _LedgerEvidence):
    """解析各片单的报告，并找出报告里缺少片源信息、需要去传输库补查的传输 ID。"""
    reports: dict[str, tuple[dict, dict[str, dict]]] = {}
    missing_transfer_ids: set[str] = set()
    for col in cols:
        cid = str(col["id"])
        report = json_dict(col.get("report"))
        tmap = _report_transfers(report)
        reports[cid] = (report, tmap)
        referenced = _referenced_transfer_ids(
            report, evidence.installed.get(cid, {}), evidence.proofs.get(cid, ())
        )
        missing_transfer_ids.update(
            tid
            for tid in referenced
            if tid and (tid not in tmap or not tmap[tid].get("tier"))
        )
    return reports, missing_transfer_ids


def _report_rows_by_key(report) -> dict[str, dict]:
    """报告里带集号的行，按集号索引。"""
    report_rows = report.get("rows")
    if not isinstance(report_rows, list):
        report_rows = []
    return {
        str(r["key"]): r
        for r in report_rows
        if isinstance(r, dict) and r.get("key")
    }


def _merge_transfer_metadata(db_transfers, report_transfers) -> Mapping[str, dict]:
    """报告优先，只补本片单缺少的片源，避免为每张片单复制整批传输。"""
    overrides = report_transfers.copy()
    for tid, transfer in report_transfers.items():
        if not transfer.get("tier") and tid in db_transfers:
            db_row = db_transfers[tid]
            overrides[tid] = {**db_row, **transfer, "tier": db_row.get("tier")}
    return ChainMap(overrides, db_transfers)


def _published_and_gone_keys(installed_map, replaced, rows_by_key):
    """已入库的集（排序后）和已被替换掉、不再算入的集。"""
    gone = {
        k
        for k in replaced
        | {k for k, r in rows_by_key.items() if r.get("replaced")}
        if k not in installed_map
    }
    published_keys = sorted(
        set(installed_map.keys())
        | {k for k, r in rows_by_key.items() if r.get("published")}
        - gone
    )
    return published_keys, gone


def _report_published_count(report, gone) -> int:
    """报告里记下的入库数，扣掉已被替换掉的集。"""
    progress_raw = report.get("progress")
    report_pub = (
        int(progress_raw.get("published") or 0)
        if isinstance(progress_raw, dict)
        else 0
    )
    if gone:
        report_pub = max(0, report_pub - len(gone))
    return report_pub


def _unpublished_summary(report, kind, report_pub) -> dict:
    """列不出任何集时，只凭报告里的入库数和保存的片源给出汇总。"""
    if report_pub > 0:
        saved_tier = report.get("source_tier")
        if saved_tier in {"bd", "dvd", "web", "mixed", "unknown"}:
            fallback = saved_tier
        elif kind == "tracking":
            fallback = "web"
        else:
            fallback = "unknown"
        return {
            "installed_keys": [],
            "published_count": report_pub,
            "source_tier": fallback,
            "episode_tiers": {},
            "episode_dests": {},
        }
    return {
        "installed_keys": [],
        "published_count": 0,
        "source_tier": None,
        "episode_tiers": {},
        "episode_dests": {},
    }


def _episode_dest(ev, row) -> str:
    """一集的入库路径：优先已入库版本，其次报告行。"""
    if ev and ev.get("dest"):
        return str(ev["dest"]).strip()
    if row and row.get("destination"):
        return str(row["destination"]).strip()
    return ""


def _report_row_trusted(row, ev) -> bool:
    """报告行是否可信：已入库、没有映射冲突，且来源与已入库版本一致（或沿用上次映射）。"""
    return bool(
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


def _explicit_or_path_tier(explicit_tier, path, roots) -> str:
    """先看明确记下的片源，判不出再从来源路径判断。"""
    tier = normalize_source_tier(explicit_tier)
    if tier == "unknown" and path:
        tier = classify_source_text(path, roots=roots)
    return tier


def _transfer_tier(tid, transfers_by_id, roots) -> str:
    """一个传输的片源：先看记下的片源，判不出再从传输标题判断。"""
    tr = transfers_by_id.get(tid)
    if not tr:
        return "unknown"
    t_val = normalize_source_tier(tr.get("tier"))
    if t_val == "unknown":
        t_val = classify_source_text(tr.get("title"), roots=roots)
    return t_val


def _proof_covers_version(payload, ev_source, ev_dest) -> bool:
    """入库回执是否按来源或输出路径明确覆盖了这个已入库版本。"""
    covered = payload.get("covered")
    dests = payload.get("destinations")
    outputs = payload.get("outputs")
    if ev_source and (
        (isinstance(covered, dict) and ev_source in covered)
        or (isinstance(dests, dict) and ev_source in dests)
    ):
        return True
    return bool(ev_dest and isinstance(outputs, dict) and ev_dest in outputs)


def _proof_transfer_ids(key, ev, proofs) -> list[str]:
    """入库回执里与这一集对得上的传输 ID：优先按路径精确匹配，其次按集号。"""
    exact: list[str] = []
    by_key: list[str] = []
    ev_source = str((ev or {}).get("source") or "")
    ev_dest = str((ev or {}).get("dest") or "")
    for tid, payload in proofs:
        if _proof_covers_version(payload, ev_source, ev_dest) and tid not in exact:
            exact.append(tid)
        pkeys = payload.get("keys")
        if isinstance(pkeys, list) and key in pkeys and tid not in by_key:
            by_key.append(tid)
    if exact:
        return exact
    # Only use key-level historical receipt when a single transfer covered that key.
    return by_key if len(by_key) == 1 else []


def _linked_transfer_ids(key, ev, row, row_trusted, proofs) -> list[str]:
    """明确关联到这一集的传输 ID，按优先顺序去重；都没有时才用唯一的覆盖传输。"""
    candidates: list[str] = []
    if ev and ev.get("transfer_id"):
        candidates.append(str(ev["transfer_id"]))
    if row_trusted and row.get("transfer_id"):
        candidates.append(str(row["transfer_id"]))
    candidates.extend(_proof_transfer_ids(key, ev, proofs))
    linked = list(dict.fromkeys(candidates))
    if not linked and row_trusted and row.get("mapping") != "previous":
        cov = [str(t) for t in (row.get("covering_transfers") or []) if t]
        if len(cov) == 1:
            linked.append(cov[0])
    return linked


def _episode_tier(key, ev, row, ctx: _TierContext) -> str:
    """按证据可信度依次判定一集的片源，前一步判不出才看下一步。"""
    row_trusted = _report_row_trusted(row, ev)
    # 1. Installed version ledger (explicit tier -> installed source path).
    tier = (
        _explicit_or_path_tier(ev.get("tier"), ev.get("source"), ctx.roots)
        if ev
        else "unknown"
    )
    # 2. Trusted published report row (explicit tier -> actual published source path).
    if tier == "unknown" and row_trusted:
        tier = _explicit_or_path_tier(
            row.get("tier"), row.get("source") or row.get("relative"), ctx.roots
        )
    # 3. Explicitly linked transfer for THIS episode (never whole-collection or multi-candidate).
    if tier == "unknown":
        for tid in _linked_transfer_ids(key, ev, row, row_trusted, ctx.proofs):
            tier = _transfer_tier(tid, ctx.transfers_by_id, ctx.roots)
            if tier != "unknown":
                break
    # 4. Only after per-episode evidence is exhausted, tracking defaults to WEB.
    if tier == "unknown" and ctx.kind == "tracking":
        tier = "web"
    return tier


def _summarize_collection(
    col, report, *, transfers_by_id, evidence: _LedgerEvidence, roots
) -> dict:
    """一个片单的已入库集、入库数、整体片源和各集片源与路径。"""
    cid = str(col["id"])
    kind = str(col.get("kind") or "archive")
    col_roots = list(roots or ())
    if col.get("library_root"):
        col_roots.append(str(col["library_root"]))
    rows_by_key = _report_rows_by_key(report)
    ctx = _TierContext(kind, col_roots, transfers_by_id, evidence.proofs.get(cid, ()))
    installed_map = evidence.installed.get(cid, {})
    published_keys, gone = _published_and_gone_keys(
        installed_map, evidence.replaced.get(cid, set()), rows_by_key
    )
    report_pub = _report_published_count(report, gone)
    if not published_keys:
        return _unpublished_summary(report, kind, report_pub)

    episode_tiers: dict[str, str] = {}
    episode_dests: dict[str, str] = {}
    for key in published_keys:
        ev = installed_map.get(key)
        row = rows_by_key.get(key)
        dest_path = _episode_dest(ev, row)
        if dest_path:
            episode_dests[key] = dest_path
        episode_tiers[key] = _episode_tier(key, ev, row, ctx)
    return {
        "installed_keys": published_keys,
        "published_count": max(len(published_keys), report_pub),
        "source_tier": summarize_tier(episode_tiers.values()),
        "episode_tiers": episode_tiers,
        "episode_dests": episode_dests,
    }


def collection_library_summaries(
    data_dir, collections, *, roots=(), evidence=None
) -> dict[str, dict]:
    """Batch-resolve published keys, counts, and per-episode source tiers without N+1 queries."""
    cols = list(collections or ())
    if not cols:
        return {}
    if evidence is None:
        evidence = load_ledger_evidence(data_dir, [str(c["id"]) for c in cols if c.get("id")])
    # Collect referenced transfer IDs that might not exist in report["transfers"].
    reports, missing_transfer_ids = _parse_reports(cols, evidence)
    db_transfers = _load_transfer_metadata(data_dir, missing_transfer_ids)

    result: dict[str, dict] = {}
    for col in cols:
        cid = str(col["id"])
        report, report_transfers = reports[cid]
        result[cid] = _summarize_collection(
            col,
            report,
            transfers_by_id=_merge_transfer_metadata(db_transfers, report_transfers),
            evidence=evidence,
            roots=roots,
        )
    return result


def collection_source_tiers(
    data_dir, collections, *, roots=()
) -> dict[str, str | None]:
    """Batch-resolve each collection's published source_tier without N+1 SQLite queries."""
    summaries = collection_library_summaries(data_dir, collections, roots=roots)
    return {cid: info["source_tier"] for cid, info in summaries.items()}
