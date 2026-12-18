"""Read a Plex server's accessible movie and TV libraries into an atomic local snapshot."""

import hashlib
import hmac
import json
import logging
import math
import re
import secrets
import sqlite3
import threading
import time
import unicodedata
from collections import Counter, defaultdict
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import NamedTuple

import requests
from fastapi import APIRouter, HTTPException, Request

from .db import add_column_if_missing, open_migrated, plex_path
from .media.ledger import (
    _CONTAINER_SUBFOLDER_RE,
    _is_windows_path,
    classify_source_text,
    summarize_tier,
)
from .schemas import responses as rs
from .schemas.base import returns
from .settings import known_media_roots
from .settings_ui import settings_metadata, settings_path

router = APIRouter()
_lock = threading.Lock()
_running = set()
_latest_config_hash: dict[tuple[str, str], str] = {}
_works_cache_lock = threading.Lock()
_works_cache: dict[tuple[str, str, float, str], list[dict]] = {}
_interval = 15 * 60
_batch = 200
_meta_batch = 50
_max_response = 32 * 1024 * 1024
# 4: works carry their Plex rating key, and every episode's watch state is stored beside them.
PLEX_SCHEMA_VERSION = 4
# A webhook only says that something changed; these bound what it may cost us.
_webhook_limit = 4 * 1024 * 1024
_webhook_settle = 1.0
_again: set[tuple[str, str]] = set()
_watch_lock = threading.Lock()
_watch_cache: dict[tuple[str, str], tuple[int, dict]] = {}
_watch_generation: dict[tuple[str, str], int] = defaultdict(int)

_LOSSLESS_AUDIO_CODECS = frozenset(
    {
        "flac",
        "truehd",
        "pcm",
        "alac",
        "mlp",
        "wav",
        "pcm_s16le",
        "pcm_s24le",
        "pcm_bluray",
        "dca-ma",
        "dtsma",
        "dts-hd ma",
        "dts_hd_ma",
    }
)
_BD_LOSSY_AUDIO_CODECS = frozenset({"dca-hra", "dtshra", "dts-hd hra", "dts_hd_hra"})
_LOSSY_AUDIO_CODECS = frozenset(
    {"aac", "ac3", "eac3", "opus", "mp3", "vorbis", "mp2", "wma"}
)
_PGS_SUB_CODECS = frozenset({"pgs", "hdmv_pgs_subtitle"})
_BITMAP_SUB_CODECS = frozenset({"vobsub", "dvd_subtitle"})
_MKV_CONTAINERS = frozenset({"mkv", "matroska"})
_MP4_CONTAINERS = frozenset({"mp4", "m4v", "mov"})
_VIDEO_CONTAINERS = frozenset(
    {
        "mkv",
        "matroska",
        "mp4",
        "m4v",
        "mov",
        "avi",
        "webm",
        "ts",
        "m2ts",
        "flv",
        "wmv",
        "ogm",
    }
)
_VALID_STREAM_TYPES = frozenset({"1", "2", "3"})
_REASON_PRIORITY = {
    "plex_section": 0,
    "tracking_root": 1,
    "filename_bd": 2,
    "filename_web": 2,
    "lossless_audio": 3,
    "bd_audio": 4,
    "pgs_subtitle": 5,
    "bitmap_subtitle": 6,
    "high_bitrate": 7,
    "mkv_external_sub": 8,
    "mp4_hardsub": 9,
    "mp4_softsub": 10,
    "mkv_softsub": 11,
    "lossy_stream_web": 12,
    "mixed": 50,
    "unknown": 99,
}
_CN_SEASON_DIGITS = {
    "1": "一",
    "2": "二",
    "3": "三",
    "4": "四",
    "5": "五",
    "6": "六",
    "7": "七",
    "8": "八",
    "9": "九",
    "10": "十",
}


class PlexError(ValueError):
    pass


def _read(session, base, path, params=None):
    try:
        with session.get(
            base + path,
            params=params,
            allow_redirects=False,
            stream=True,
            timeout=(5, 20),
        ) as res:
            if res.status_code in (401, 403):
                raise PlexError(f"Plex 授权失败，请在{settings_path('plex_token')}检查访问令牌和媒体库权限")
            if res.status_code != 200:
                raise PlexError(
                    f"Plex 服务返回 HTTP {res.status_code}，请在{settings_path('plex_url')}检查服务器地址"
                )
            data = bytearray()
            for chunk in res.iter_content(65536):
                data.extend(chunk)
                if len(data) > _max_response:
                    raise PlexError("Plex 媒体信息超过单页大小限制")
        container = json.loads(data)["MediaContainer"]
        if not isinstance(container, dict):
            raise TypeError
        return container
    except (requests.RequestException, OSError):
        raise PlexError(f"无法连接 Plex，请检查网络、服务器状态及{settings_path('plex_url')}中的地址") from None
    except (ValueError, TypeError, KeyError) as exc:
        if isinstance(exc, PlexError):
            raise
        raise PlexError("Plex 返回的媒体信息格式不正确") from None


def _session(config):
    session = requests.Session()
    session.trust_env = False
    session.headers.update(
        {
            "Accept": "application/json",
            "X-Plex-Product": "Hoshi Archive",
            "X-Plex-Client-Identifier": "hoshi-archive",
        }
    )
    if config.get("plex_token"):
        session.headers["X-Plex-Token"] = config["plex_token"]
    return session


def _sections(session, base):
    sections = _read(session, base, "/library/sections")
    entries = sections.get("Directory", [])
    if not isinstance(entries, list) or (
        not entries and sections.get("size") not in (0, "0")
    ):
        raise PlexError("Plex 未返回有效的媒体库列表")
    if not all(isinstance(row, dict) for row in entries):
        raise PlexError("Plex 媒体库列表含无效条目")
    selected = [row for row in entries if row.get("type") in ("movie", "show")]
    if any(not str(row.get("key", "")).isdecimal() for row in selected):
        raise PlexError("Plex 返回了无效的媒体库标识")
    return selected


def test_connection(config):
    if not config.get("plex_url"):
        return {
            "ok": False,
            "message": f"请在{settings_path('plex_url')}填写 Plex 服务器地址",
            **settings_metadata("plex_url"),
        }
    try:
        with _session(config) as session:
            sections = _sections(session, config["plex_url"].rstrip("/"))
        return {
            "ok": True,
            "message": f"Plex 连接成功，可读取 {len(sections)} 个电影和剧集库",
        }
    except PlexError as exc:
        return {
            "ok": False, "message": str(exc),
            **settings_metadata(None, target=("plex", "connection")),
        }


def _items(session, base, section, kind):
    offset = 0
    seen = set()
    while True:
        page = _read(
            session,
            base,
            f"/library/sections/{section}/all",
            {
                "type": kind,
                "includeGuids": 1,
                "includeMedia": 1,
                "X-Plex-Container-Start": offset,
                "X-Plex-Container-Size": _batch,
            },
        )
        rows = page.get("Metadata", [])
        if not isinstance(rows, list) or int(page.get("size", len(rows))) != len(rows):
            raise PlexError("Plex 媒体库分页响应不完整")
        total = page.get("totalSize")
        if int(page.get("offset", offset)) != offset or (
            not rows and total is not None and offset < int(total)
        ):
            raise PlexError("Plex 媒体库分页发生变化，请重新同步")
        for row in rows:
            key = str(row.get("ratingKey") or "")
            if not key or key in seen:
                raise PlexError("Plex 媒体库分页含重复或缺失的条目，请重新同步")
            seen.add(key)
            yield row
        offset += len(rows)
        if not rows or (
            offset >= int(total) if total is not None else len(rows) < _batch
        ):
            return


def _ids(row):
    values = [row.get("guid"), *(entry.get("id") for entry in row.get("Guid", []))]
    ids = set()
    for value in values:
        match = re.fullmatch(
            r"(?:com\.plexapp\.agents\.)?(tmdb|themoviedb|tvdb|thetvdb)://(\d+)(?:\?[^\s]*)?",
            str(value),
        )
        if match:
            provider = "tmdb" if match[1] in ("tmdb", "themoviedb") else "tvdb"
            ids.add(f"{provider}:{match[2]}")
    return sorted(ids)


def _part_available(part):
    return (
        isinstance(part, dict)
        and str(part.get("exists", "1")).lower() not in ("0", "false")
        and str(part.get("accessible", "1")).lower() not in ("0", "false")
    )


def _accessible_media_groups(row):
    """Yield (media_dict, [accessible_part_dicts]) preserving Plex Media version boundaries."""
    media_list = row.get("Media") if isinstance(row, dict) else None
    if not isinstance(media_list, list):
        return
    for media in media_list:
        if not isinstance(media, dict):
            continue
        parts = media.get("Part")
        if not isinstance(parts, list):
            continue
        avail = [part for part in parts if _part_available(part)]
        if avail:
            yield media, avail


def _accessible_media_parts(row):
    for media, parts in _accessible_media_groups(row):
        for part in parts:
            yield media, part


def _accessible_parts(row):
    for _, part in _accessible_media_parts(row):
        yield part


def _available(row):
    return any(True for _ in _accessible_parts(row))


def canonical_path(path_str: str) -> str:
    """Normalize slashes cleanly; fold case ONLY on Windows drive/UNC paths (preserve POSIX case)."""
    raw = str(path_str or "").strip()
    if not raw:
        return ""
    norm = raw.replace("\\", "/")
    is_unc = norm.startswith("//")
    if is_unc:
        norm = "//" + re.sub(r"/+", "/", norm[2:])
    else:
        norm = re.sub(r"/+", "/", norm)
    if len(norm) > 1 and not (len(norm) == 3 and norm[1:3] == ":/"):
        norm = norm.rstrip("/")
    return norm.casefold() if _is_windows_path(norm) else norm


def path_under_prefix(path_str: str, prefix_str: str) -> bool:
    """OS-aware prefix match: case-sensitive for POSIX, case-insensitive for Windows."""
    canon_path = canonical_path(path_str)
    canon_prefix = canonical_path(prefix_str)
    if not canon_path or not canon_prefix:
        return False
    if _is_windows_path(canon_path) != _is_windows_path(canon_prefix):
        return False
    if canon_prefix == "/":
        return canon_path.startswith("/")
    return canon_path == canon_prefix or canon_path.startswith(canon_prefix + "/")


def _path_parent(canon_path: str) -> str:
    if not canon_path or "/" not in canon_path:
        return ""
    idx = canon_path.rfind("/")
    if idx <= 0:
        return "/" if canon_path.startswith("/") else ""
    parent = canon_path[:idx]
    return "" if parent == "/" else parent


def _path_name(canon_path: str) -> str:
    if not canon_path:
        return ""
    idx = canon_path.rfind("/")
    return canon_path[idx + 1 :] if idx >= 0 else canon_path


def _tracking_prefixes(config) -> list[str]:
    if not isinstance(config, dict):
        return []
    tv = canonical_path(config.get("tv_root") or "")
    prefixes: list[str] = []
    for key in ("tracking_root", "plex_tracking_root"):
        cand = canonical_path(config.get(key) or "")
        if cand and cand != tv:
            prefixes.append(cand)
    return sorted(set(prefixes), key=len, reverse=True)


def _in_tracking_root(raw_file: str, tracking_prefixes) -> bool:
    if not tracking_prefixes or not raw_file:
        return False
    canon = canonical_path(raw_file)
    return any(path_under_prefix(canon, prefix) for prefix in tracking_prefixes)


def _config_hash(config) -> str:
    if not isinstance(config, dict):
        return ""
    fields = [
        canonical_path(config.get(k) or "")
        for k in (
            "download_root",
            "tv_root",
            "movie_root",
            "tracking_root",
            "plex_tracking_root",
        )
    ]
    return hashlib.sha256(json.dumps(fields).encode()).hexdigest()[:16]


def _safe_int(value) -> int:
    if value in (None, "") or isinstance(value, bool):
        return 0
    try:
        num = float(value)
        if not math.isfinite(num):
            return 0
        return int(num)
    except (ValueError, TypeError, OverflowError):
        return 0


def _part_container(media, part) -> str:
    raw = str(part.get("container") or media.get("container") or "").strip().lower()
    if raw:
        return raw
    raw_file = part.get("file")
    if isinstance(raw_file, str) and raw_file.strip():
        ext = PurePosixPath(raw_file.replace("\\", "/")).suffix.lstrip(".").lower()
        if ext:
            return ext
    return ""


def _classify_audio_codec(codec, profile="") -> str | None:
    c = str(codec or "").strip().lower()
    p = str(profile or "").strip().lower()
    if not c:
        return None
    if c in _LOSSLESS_AUDIO_CODECS or c.startswith("pcm"):
        return "lossless_audio"
    if c in _BD_LOSSY_AUDIO_CODECS:
        return "bd_audio"
    if c in {"dca", "dts"}:
        tokens = set(re.split(r"[^a-z0-9]+", p))
        if "ma" in tokens or "lossless" in tokens or "x" in tokens and "ma" in p:
            return "lossless_audio"
        if "hra" in tokens or "hd" in tokens:
            return "bd_audio"
    return None


def _is_lossy_audio(codec) -> bool:
    return str(codec or "").strip().lower() in _LOSSY_AUDIO_CODECS


def _is_high_bitrate(media) -> bool:
    bitrate = _safe_int(media.get("bitrate"))
    if bitrate <= 0:
        return False
    height = _safe_int(media.get("height"))
    if height <= 0:
        res = str(media.get("videoResolution") or "").strip().lower()
        height = 2160 if res == "4k" else _safe_int(res)
    if height > 1080:
        return bitrate >= 28000
    return bitrate >= 15000


def _valid_streams(part) -> list[dict]:
    streams = part.get("Stream")
    if not isinstance(streams, list):
        return []
    return [
        s
        for s in streams
        if isinstance(s, dict) and str(s.get("streamType") or "") in _VALID_STREAM_TYPES
    ]


def _classify_part_streams(media, part, *, allow_media_fallback=False) -> tuple[str, str]:
    media_audio = _classify_audio_codec(media.get("audioCodec"), media.get("audioProfile"))
    if media_audio:
        return "bd", media_audio
    if _is_high_bitrate(media):
        return "bd", "high_bitrate"
    container = _part_container(media, part)
    valid_streams = _valid_streams(part)
    if valid_streams:
        best_audio = None
        for stream in valid_streams:
            if str(stream.get("streamType")) == "2":
                audio_kind = _classify_audio_codec(
                    stream.get("codec"), stream.get("profile")
                )
                if audio_kind == "lossless_audio":
                    return "bd", "lossless_audio"
                if audio_kind and best_audio is None:
                    best_audio = audio_kind
        if best_audio:
            return "bd", best_audio
        sub_streams = [s for s in valid_streams if str(s.get("streamType")) == "3"]
        has_bitmap_sub = False
        for stream in sub_streams:
            sc = str(stream.get("codec") or "").strip().lower()
            if sc in _PGS_SUB_CODECS:
                return "bd", "pgs_subtitle"
            if sc in _BITMAP_SUB_CODECS:
                has_bitmap_sub = True
        if has_bitmap_sub:
            return "bd", "bitmap_subtitle"
        has_external_sub = any(bool(str(s.get("key") or "").strip()) for s in sub_streams)
        has_embedded_sub = any(not str(s.get("key") or "").strip() for s in sub_streams)
        if container in _MKV_CONTAINERS and has_external_sub:
            return "bd", "mkv_external_sub"
        if container in _MP4_CONTAINERS:
            if has_external_sub:
                return "web", "lossy_stream_web"
            if has_embedded_sub:
                return "web", "mp4_softsub"
            return "web", "mp4_hardsub"
        if container in _MKV_CONTAINERS and has_embedded_sub:
            return "web", "mkv_softsub"
        if container in _VIDEO_CONTAINERS:
            return "web", "lossy_stream_web"
    # On transient /library/metadata failure with no cached stream proof, only fall back
    # for MP4 lossy streams; never downgrade an uninspected MKV that might carry PGS/external subs.
    if (
        allow_media_fallback
        and container in _MP4_CONTAINERS
        and _is_lossy_audio(media.get("audioCodec"))
    ):
        return "web", "lossy_stream_web"
    return "unknown", "unknown"


def _part_cache_sig(rating_key: str, part: dict, updated_at) -> tuple[str, str]:
    """Return (strict_sig, fallback_sig) for stream-probe caching across syncs."""
    raw_file = part.get("file") if isinstance(part.get("file"), str) else ""
    canon_file = canonical_path(raw_file) if raw_file.strip() else ""
    pid = str(part.get("id") or "").strip()
    size = str(_safe_int(part.get("size")))
    upd = str(updated_at or "").strip()
    base = canon_file or (f"rk:{rating_key}:p:{pid}" if pid else "")
    if not base:
        return "", ""
    return f"{base}|{size}|{upd}", f"{base}|{size}"


def _classify_part_fast(
    media,
    part,
    *,
    roots=(),
    tracking_prefixes=(),
    allow_parent=True,
    allow_grandparent=True,
) -> tuple[str, str]:
    raw_file = part.get("file") if isinstance(part.get("file"), str) else ""
    if raw_file.strip() and _in_tracking_root(raw_file, tracking_prefixes):
        return "web", "tracking_root"
    if raw_file.strip():
        text_tier = classify_source_text(
            raw_file,
            roots=roots,
            allow_parent=allow_parent,
            allow_grandparent=allow_grandparent,
        )
        if text_tier in {"bd", "web"}:
            return text_tier, f"filename_{text_tier}"
    return _classify_part_streams(media, part, allow_media_fallback=False)


def _summarize_tier_reason(pairs: list[tuple[str, str]]) -> tuple[str, str]:
    tiers = [t for t, _ in pairs]
    tier = summarize_tier(tiers) or "unknown"
    if tier == "mixed":
        return "mixed", "mixed"
    if tier in {"bd", "web"}:
        matching = [r for t, r in pairs if t == tier and r and r != "unknown"]
        if matching:
            best = min(matching, key=lambda r: _REASON_PRIORITY.get(r, 90))
            return tier, best
        return tier, f"filename_{tier}"
    return "unknown", "unknown"


def _resolve_single_media_pairs(pairs: list[tuple[str, str]]) -> tuple[str, str]:
    """Resolve stacked parts (e.g. CD1/CD2) within ONE Media version into one (tier, reason)."""
    known = [(t, r) for t, r in pairs if t in {"bd", "web", "mixed"}]
    if not known:
        return "unknown", "unknown"
    best_prio = min(_REASON_PRIORITY.get(r, 90) for _, r in known)
    top = [(t, r) for t, r in known if _REASON_PRIORITY.get(r, 90) == best_prio]
    return _summarize_tier_reason(top)


def _classify_item_versions(
    row,
    *,
    roots=(),
    tracking_prefixes=(),
    allow_media_fallback=False,
    part_dir_flags=None,
    allow_parent=True,
    allow_grandparent=True,
    stream_cache: dict[str, tuple[str, str]] | None = None,
    fallback_cache: dict[str, tuple[str, str]] | None = None,
    cache_writes: dict[str, tuple[str, str]] | None = None,
    use_fallback_cache=False,
) -> tuple[str, str, bool, list[list[str]]]:
    """Classify each Plex Media version independently and return (tier, reason, needs_enrich, parts_obs).

    parts_obs is a list of [canonical_file, tier, reason] entries (one per accessible Media version/file).
    """
    rating_key = str(row.get("ratingKey") or "")
    updated_at = row.get("updatedAt")
    edition = row.get("editionTitle")
    edition_tier = (
        classify_source_text(edition)
        if isinstance(edition, str) and edition.strip()
        else "unknown"
    )
    media_results: list[tuple[str, str]] = []
    parts_obs: list[list[str]] = []
    needs_enrich = False

    for media, parts in _accessible_media_groups(row):
        part_pairs: list[tuple[str, str]] = []
        part_files: list[str] = []
        media_needs_enrich = False
        for part in parts:
            raw_file = part.get("file") if isinstance(part.get("file"), str) else ""
            canon_file = canonical_path(raw_file) if raw_file.strip() else ""
            if canon_file:
                part_files.append(canon_file)
            p_allow_parent, p_allow_grand = (
                part_dir_flags(canon_file)
                if part_dir_flags is not None
                else (allow_parent, allow_grandparent)
            )
            tier, reason = _classify_part_fast(
                media,
                part,
                roots=roots,
                tracking_prefixes=tracking_prefixes,
                allow_parent=p_allow_parent,
                allow_grandparent=p_allow_grand,
            )
            has_streams = bool(_valid_streams(part))
            strict_sig, fb_sig = _part_cache_sig(rating_key, part, updated_at)
            if (
                tier in {"bd", "web"}
                and has_streams
                and reason not in {"tracking_root", "filename_bd", "filename_web", "plex_section"}
                and strict_sig
                and cache_writes is not None
            ):
                cache_writes[strict_sig] = (tier, reason)
            if tier == "unknown" and not has_streams:
                if stream_cache and strict_sig and strict_sig in stream_cache:
                    tier, reason = stream_cache[strict_sig]
                elif use_fallback_cache and fallback_cache and fb_sig and fb_sig in fallback_cache:
                    tier, reason = fallback_cache[fb_sig]
            if tier == "unknown" and allow_media_fallback:
                tier, reason = _classify_part_streams(media, part, allow_media_fallback=True)
            if tier == "unknown" and not has_streams:
                media_needs_enrich = True
            part_pairs.append((tier, reason))
        m_tier, m_reason = _resolve_single_media_pairs(part_pairs)
        if m_tier == "unknown" and edition_tier in {"bd", "web"}:
            m_tier, m_reason = edition_tier, f"filename_{edition_tier}"
            media_needs_enrich = False
        if m_tier != "unknown":
            media_needs_enrich = False
        if media_needs_enrich and rating_key.isdecimal():
            needs_enrich = True
        media_results.append((m_tier, m_reason))
        rep_file = part_files[0] if part_files else ""
        parts_obs.append([rep_file, m_tier, m_reason])

    tier, reason = _summarize_tier_reason(media_results)
    return tier, reason, needs_enrich, parts_obs


def _item_classify(
    row,
    *,
    roots=(),
    tracking_prefixes=(),
    allow_media_fallback=False,
    allow_parent=True,
    allow_grandparent=True,
) -> tuple[str, str, bool]:
    tier, reason, needs_enrich, _ = _classify_item_versions(
        row,
        roots=roots,
        tracking_prefixes=tracking_prefixes,
        allow_media_fallback=allow_media_fallback,
        allow_parent=allow_parent,
        allow_grandparent=allow_grandparent,
    )
    return tier, reason, needs_enrich


def _item_source_tier(row, *, roots=(), tracking_prefixes=()):
    return _item_classify(row, roots=roots, tracking_prefixes=tracking_prefixes)[0]


def _merge_metadata_streams(orig_row: dict, fetched_row: dict) -> dict:
    """Merge fetched Part.Stream details onto orig_row without dropping any existing Media/Part."""
    if not isinstance(fetched_row, dict):
        return orig_row
    orig_media = orig_row.get("Media")
    fetched_media = fetched_row.get("Media")
    if not isinstance(orig_media, list) or not isinstance(fetched_media, list):
        return orig_row
    fetched_parts_by_id: dict[str, tuple[dict, dict]] = {}
    fetched_parts_by_file: dict[str, tuple[dict, dict]] = {}
    fetched_flat: list[tuple[dict, dict]] = []
    for fm in fetched_media:
        if not isinstance(fm, dict):
            continue
        fparts = fm.get("Part")
        if not isinstance(fparts, list):
            continue
        for fp in fparts:
            if not isinstance(fp, dict):
                continue
            fetched_flat.append((fm, fp))
            if fp.get("id") is not None:
                fetched_parts_by_id[str(fp["id"])] = (fm, fp)
            raw_f = fp.get("file") if isinstance(fp.get("file"), str) else ""
            if raw_f.strip():
                fetched_parts_by_file[canonical_path(raw_f)] = (fm, fp)

    merged_media = []
    flat_idx = 0
    for om in orig_media:
        if not isinstance(om, dict):
            merged_media.append(om)
            continue
        oparts = om.get("Part")
        if not isinstance(oparts, list):
            merged_media.append(om)
            continue
        new_media = dict(om)
        new_parts = []
        for op in oparts:
            if not isinstance(op, dict):
                new_parts.append(op)
                continue
            matched = None
            if op.get("id") is not None:
                matched = fetched_parts_by_id.get(str(op["id"]))
            if matched is None:
                raw_f = op.get("file") if isinstance(op.get("file"), str) else ""
                if raw_f.strip():
                    matched = fetched_parts_by_file.get(canonical_path(raw_f))
            if matched is None and flat_idx < len(fetched_flat):
                matched = fetched_flat[flat_idx]
            flat_idx += 1
            if matched is not None:
                fm, fp = matched
                for mk in ("container", "audioCodec", "audioProfile", "bitrate", "height", "videoResolution"):
                    if not new_media.get(mk) and fm.get(mk) is not None:
                        new_media[mk] = fm[mk]
                np = dict(op)
                for pk in ("container", "file", "size", "Stream"):
                    if fp.get(pk) is not None and (pk == "Stream" or not np.get(pk)):
                        np[pk] = fp[pk]
                new_parts.append(np)
            else:
                new_parts.append(op)
        new_media["Part"] = new_parts
        merged_media.append(new_media)
    merged = dict(orig_row)
    merged["Media"] = merged_media
    if fetched_row.get("editionTitle") and not merged.get("editionTitle"):
        merged["editionTitle"] = fetched_row["editionTitle"]
    return merged


def _fetch_metadata_chunk(session, base, keys: list[str]) -> dict[str, dict]:
    """Fetch one metadata batch, retrying missing/failed keys in smaller chunks once."""
    clean_keys = [k for k in dict.fromkeys(keys) if str(k).isdecimal()]
    if not clean_keys:
        return {}
    wanted = set(clean_keys)
    found: dict[str, dict] = {}
    try:
        container = _read(session, base, f"/library/metadata/{','.join(clean_keys)}")
        rows = container.get("Metadata", [])
        if isinstance(rows, list):
            for row in rows:
                if isinstance(row, dict) and row.get("ratingKey"):
                    rk = str(row["ratingKey"])
                    if rk in wanted:
                        found[rk] = row
    except PlexError:
        if len(clean_keys) > 10:
            # Split once into smaller batches in case of 32 MiB response limit or transient issue.
            for offset in range(0, len(clean_keys), 10):
                sub = clean_keys[offset : offset + 10]
                try:
                    sub_container = _read(session, base, f"/library/metadata/{','.join(sub)}")
                    for row in sub_container.get("Metadata", []) or ():
                        if isinstance(row, dict) and row.get("ratingKey"):
                            rk = str(row["ratingKey"])
                            if rk in wanted:
                                found[rk] = row
                except PlexError:
                    continue
        return found

    missing = [k for k in clean_keys if k not in found]
    if missing and len(missing) < len(clean_keys):
        try:
            retry_container = _read(session, base, f"/library/metadata/{','.join(missing)}")
            for row in retry_container.get("Metadata", []) or ():
                if isinstance(row, dict) and row.get("ratingKey"):
                    rk = str(row["ratingKey"])
                    if rk in wanted:
                        found[rk] = row
        except PlexError:
            pass
    return found


def _parse_end_episode(start_num: int, raw_last) -> int:
    if raw_last in (None, "") or isinstance(raw_last, bool):
        return start_num
    try:
        last = int(raw_last)
    except (ValueError, TypeError):
        return start_num
    return last if start_num <= last <= start_num + 100 else start_num


def _section_summary(sec: dict) -> dict:
    locs = [
        str(loc.get("path")).strip()
        for loc in (sec.get("Location") or [])
        if isinstance(loc, dict)
        and isinstance(loc.get("path"), str)
        and loc.get("path").strip()
    ]
    return {
        "key": str(sec["key"]),
        "title": str(sec.get("title") or f"媒体库 {sec['key']}"),
        "type": str(sec["type"]),
        "locations": locs,
    }


def _record_season_reason(season_reasons: dict, season: str, tier: str, reason: str):
    if tier not in {"bd", "web"} or not reason or reason == "unknown":
        return
    per_season = season_reasons.setdefault(season, {})
    prev = per_season.get(tier)
    if not prev or _REASON_PRIORITY.get(reason, 90) < _REASON_PRIORITY.get(prev, 90):
        per_season[tier] = reason


def _season_folder_mentions_season(folder_name: str, season_str: str) -> bool:
    if not folder_name or not season_str or not season_str.isdecimal():
        return False
    num = int(season_str)
    if num <= 0:
        return bool(re.search(r"(?<![a-z0-9])(?:s0?0|specials?|ova|sp)(?![a-z0-9])", folder_name, re.IGNORECASE))
    padded = f"{num:02d}"
    pat = (
        rf"(?<![a-z0-9])(?:s0*{num}|season[ ._-]*0*{num}|part[ ._-]*{num}|cour[ ._-]*{num}"
        rf"|{num}(?:nd|rd|th)\s*season)(?![a-z0-9])"
    )
    if re.search(pat, folder_name, re.IGNORECASE):
        return True
    cn = _CN_SEASON_DIGITS.get(str(num))
    if cn and f"第{cn}季" in folder_name:
        return True
    return f"第{num}季" in folder_name or f"第{padded}季" in folder_name


def _record_episode_result(show: dict, season: str, start_num: int, last: int, ep_tier: str, ep_reason: str, parts_obs: list[list[str]]):
    tier_map = show["season_tiers"].setdefault(season, {})
    ep_parts_map = show.setdefault("season_ep_parts", {}).setdefault(season, {})
    for ep_num in range(start_num, last + 1):
        ep_key = str(ep_num)
        prev = tier_map.get(ep_key)
        tier_map[ep_key] = summarize_tier([prev, ep_tier]) if prev else ep_tier
        existing_obs = ep_parts_map.setdefault(ep_key, [])
        for obs in parts_obs:
            # Replace placeholder unknown entry for same canonical file when enriched, else append.
            if obs[0]:
                replaced = False
                for idx, old in enumerate(existing_obs):
                    if old[0] == obs[0]:
                        if _REASON_PRIORITY.get(obs[2], 99) < _REASON_PRIORITY.get(old[2], 99):
                            existing_obs[idx] = obs
                        replaced = True
                        break
                if not replaced:
                    existing_obs.append(obs)
            elif not existing_obs or obs[1] != "unknown":
                existing_obs.append(obs)
        # Recompute slot tier cleanly from deduplicated file observations for this episode.
        if existing_obs:
            slot_tier = summarize_tier([o[1] for o in existing_obs])
            if slot_tier:
                tier_map[ep_key] = slot_tier
    _record_season_reason(show["season_reasons"], season, ep_tier, ep_reason)


class _ListedEpisode(NamedTuple):
    """An available episode from the first pass, classified only in the second."""

    show: dict
    season: str
    start: int
    last: int
    item: dict


class _TvSection(NamedTuple):
    roots: list[str]
    shows: dict[str, dict]
    episodes: list[_ListedEpisode]


class _EpisodeDirIndex(NamedTuple):
    """How one TV section's episode folders are shared, keyed by canonical folder path."""

    roots: set[str]
    seasons: dict[str, set[tuple[int, str]]]
    containers: dict[str, set[str]]
    has_season_subfolder: set[str]


@dataclass(frozen=True)
class _ItemClassifier:
    """Source-tier classification options shared by every item of one library read."""

    tracking_prefixes: list[str]
    stream_cache: dict[str, tuple[str, str]] | None
    fallback_cache: dict[str, tuple[str, str]] | None
    cache_writes: dict[str, tuple[str, str]]

    def from_listing(self, row, roots, part_dir_flags=None):
        """Classify a row as the section listing returned it."""
        return _classify_item_versions(
            row,
            roots=roots,
            tracking_prefixes=self.tracking_prefixes,
            part_dir_flags=part_dir_flags,
            stream_cache=self.stream_cache,
            cache_writes=self.cache_writes,
        )

    def from_metadata(self, row, fetched_row, roots, part_dir_flags=None):
        """Classify again with the fetched streams; without them, fall back to caches and media hints."""
        merged = _merge_metadata_streams(row, fetched_row) if fetched_row else row
        return _classify_item_versions(
            merged,
            roots=roots,
            tracking_prefixes=self.tracking_prefixes,
            allow_media_fallback=(fetched_row is None),
            part_dir_flags=part_dir_flags,
            stream_cache=self.stream_cache,
            fallback_cache=self.fallback_cache,
            cache_writes=self.cache_writes,
            use_fallback_cache=(fetched_row is None),
        )


@dataclass
class _PendingMovie:
    """A movie whose listing lacked stream details, waiting for its full metadata."""

    work: dict
    row: dict
    roots: list[str]

    def apply(self, classifier: _ItemClassifier, fetched_row):
        tier, reason, _, parts_obs = classifier.from_metadata(self.row, fetched_row, self.roots)
        _set_movie_source(self.work, tier, reason, parts_obs)


@dataclass
class _PendingEpisode:
    """An episode whose listing lacked stream details, waiting for its full metadata."""

    episode: _ListedEpisode
    roots: list[str]
    dir_flags: Callable[[str], tuple[bool, bool]]

    def apply(self, classifier: _ItemClassifier, fetched_row):
        ep = self.episode
        ep_tier, ep_reason, _, parts_obs = classifier.from_metadata(
            ep.item, fetched_row, self.roots, self.dir_flags
        )
        if ep_tier != "unknown" or parts_obs:
            _record_episode_result(
                ep.show, ep.season, ep.start, ep.last, ep_tier, ep_reason, parts_obs
            )


class _MetadataBatch:
    """Bounded buffer of items needing full metadata, fetched every _meta_batch keys across all sections."""

    def __init__(self, session, base, classifier: _ItemClassifier):
        self._session = session
        self._base = base
        self._classifier = classifier
        self._pending: list[tuple[str, _PendingMovie | _PendingEpisode]] = []

    def add(self, rating_key: str, entry: _PendingMovie | _PendingEpisode):
        self._pending.append((rating_key, entry))
        self.flush(force=False)

    def flush(self, force=False):
        if not self._pending or (not force and len(self._pending) < _meta_batch):
            return
        keys = [rating_key for rating_key, _ in self._pending]
        fetched = _fetch_metadata_chunk(self._session, self._base, keys)
        for rating_key, entry in self._pending:
            entry.apply(self._classifier, fetched.get(rating_key))
        self._pending.clear()


def _new_work(meta: dict, sec_info: dict, kind: str) -> dict:
    return {
        "kind": kind,
        "section_key": sec_info["key"],
        "section_title": sec_info["title"],
        "section_locations": sec_info["locations"],
        "ids": _ids(meta),
        "titles": [t for t in [meta.get("title"), meta.get("originalTitle")] if t],
        "year": str(meta.get("year") or "")[:4],
        "seasons": {},
        "episode_ids": {},
        "rating_key": str(meta.get("ratingKey") or ""),
    }


def _set_movie_source(work: dict, tier: str, reason: str, parts_obs: list[list[str]]):
    work["source_tier"] = tier
    work["source_reason"] = reason
    work["movie_parts"] = parts_obs


def _read_movies(session, base, section_key, sec_info, roots, *, classifier, batch, watch) -> list[dict]:
    """List one movie section: classify each available movie and queue those that need metadata."""
    movies = []
    for meta in _items(session, base, section_key, 1):
        if not _available(meta):
            continue
        work = _new_work(meta, sec_info, "movie")
        if watch is not None and work["rating_key"]:
            watch.append((work["rating_key"], "", 0, 0, 0, *_watch_fields(meta)))
        tier, reason, needs_enrich, parts_obs = classifier.from_listing(meta, roots)
        _set_movie_source(work, tier, reason, parts_obs)
        movies.append(work)
        rk = str(meta.get("ratingKey") or "")
        if needs_enrich and rk.isdecimal():
            batch.add(rk, _PendingMovie(work, meta, roots))
    return movies


def _read_show_headers(session, base, section_key, sec_info) -> dict[str, dict]:
    """List one TV section's shows as empty TV works keyed by rating key."""
    shows = {}
    for meta in _items(session, base, section_key, 2):
        work = _new_work(meta, sec_info, "tv")
        ordering = str(meta.get("showOrdering") or "").strip()
        if ordering:
            work["show_ordering"] = ordering
        work["season_tiers"] = {}
        work["season_reasons"] = {}
        work["season_ep_parts"] = {}
        shows[str(meta["ratingKey"])] = work
    return shows


def _read_show_episodes(
    session, base, section_key, shows, global_show_seasons, watch
) -> list[_ListedEpisode]:
    """List one TV section's available episodes and place each in its show, without classifying yet."""
    listed = []
    for item in _items(session, base, section_key, 4):
        show = shows.get(str(item.get("grandparentRatingKey")))
        if not show or not _available(item):
            continue
        season = str(item.get("parentIndex", ""))
        number = str(item.get("index", ""))
        if not season.isdecimal() or not number.isdecimal():
            continue
        start_num = int(number)
        last = _parse_end_episode(start_num, item.get("index2"))
        parts = show["seasons"].setdefault(season, set())
        parts.update(range(start_num, last + 1))
        for gid in show["ids"]:
            global_show_seasons[gid].add(season)
        listed.append(_ListedEpisode(show, season, start_num, last, item))
        if watch is not None and item.get("ratingKey"):
            watch.append(
                (
                    str(item["ratingKey"]),
                    show["rating_key"],
                    int(season),
                    start_num,
                    last,
                    *_watch_fields(item),
                )
            )
        _record_episode_position(show, item, int(season), start_num, last)
    return listed


def _record_episode_position(show: dict, item: dict, season_num: int, start_num: int, last: int):
    """Map the episode's own external IDs to its span and note files that hold several episodes."""
    pos = [season_num, start_num, last] if last > start_num else [season_num, start_num]
    for guid in _ids(item):
        show["episode_ids"][guid] = pos
    if last > start_num:
        show.setdefault("multi_episodes", []).append([season_num, start_num, last])


def _index_episode_dirs(roots, episodes: list[_ListedEpisode]) -> _EpisodeDirIndex:
    """Record which seasons and containers share each episode folder, and which folders hold season subfolders."""
    root_canon_set = {canonical_path(r) for r in roots if canonical_path(r)}
    dir_seasons: dict[str, set[tuple[int, str]]] = defaultdict(set)
    dir_containers: dict[str, set[str]] = defaultdict(set)
    grand_has_season_sub: set[str] = set()
    for ep in episodes:
        for media, part in _accessible_media_parts(ep.item):
            raw_f = part.get("file") if isinstance(part.get("file"), str) else ""
            if not raw_f.strip():
                continue
            cf = canonical_path(raw_f)
            pdir = _path_parent(cf)
            if not pdir:
                continue
            dir_seasons[pdir].add((id(ep.show), ep.season))
            cont = _part_container(media, part)
            if cont:
                dir_containers[pdir].add(cont)
            pname = _path_name(pdir)
            if _CONTAINER_SUBFOLDER_RE.fullmatch(pname.strip()):
                gdir = _path_parent(pdir)
                if gdir:
                    grand_has_season_sub.add(gdir)
    return _EpisodeDirIndex(root_canon_set, dir_seasons, dir_containers, grand_has_season_sub)


def _episode_dir_flags(
    index: _EpisodeDirIndex, season: str, multi_season: bool
) -> Callable[[str], tuple[bool, bool]]:
    """Build the part_dir_flags callback: may a file's parent / grandparent folder name vote on its source?"""

    def dir_flags(canon_file: str) -> tuple[bool, bool]:
        if not canon_file:
            return False, False
        pdir = _path_parent(canon_file)
        if not pdir or pdir in index.roots:
            return False, False
        pname = _path_name(pdir)
        gdir = _path_parent(pdir)
        gname = _path_name(gdir) if gdir else ""
        parent_shared = (
            len(index.seasons.get(pdir, ())) > 1
            or len(index.containers.get(pdir, ())) > 1
            or pdir in index.has_season_subfolder
        )
        # Flat show directory for Season 2+/Specials directly under a library root
        # is a show-level folder unless it explicitly names that season.
        if (
            not parent_shared
            and season != "1"
            and not _CONTAINER_SUBFOLDER_RE.fullmatch(pname.strip())
            and not _season_folder_mentions_season(pname, season)
            and (gdir in index.roots or not gdir)
        ):
            parent_shared = True
        allow_parent = not parent_shared
        grand_shared = (
            multi_season
            or not gdir
            or gdir in index.roots
            or len(index.containers.get(pdir, ())) > 1
            or (season != "1" and not _season_folder_mentions_season(gname, season))
        )
        allow_grand = allow_parent and not grand_shared
        return allow_parent, allow_grand

    return dir_flags


def _classify_tv_section(
    tv: _TvSection,
    global_show_seasons: dict[str, set[str]],
    classifier: _ItemClassifier,
    batch: _MetadataBatch,
):
    """Classify one TV section's listed episodes with folder-role and cross-library season awareness."""
    index = _index_episode_dirs(tv.roots, tv.episodes)
    for ep in tv.episodes:
        multi_season = len(ep.show["seasons"]) > 1 or any(
            len(global_show_seasons.get(gid, ())) > 1 for gid in ep.show["ids"]
        )
        dir_flags = _episode_dir_flags(index, ep.season, multi_season)
        ep_tier, ep_reason, needs_enrich, parts_obs = classifier.from_listing(
            ep.item, tv.roots, dir_flags
        )
        _record_episode_result(
            ep.show, ep.season, ep.start, ep.last, ep_tier, ep_reason, parts_obs
        )
        rk = str(ep.item.get("ratingKey") or "")
        if needs_enrich and rk.isdecimal():
            batch.add(rk, _PendingEpisode(ep, tv.roots, dir_flags))


def _finish_shows(shows: dict[str, dict]) -> tuple[list[dict], int]:
    """Sort each show's season episodes; return the shows that have any, and their episode count."""
    kept = []
    episodes = 0
    for show in shows.values():
        show["seasons"] = {s: sorted(eps) for s, eps in show["seasons"].items()}
        if show["seasons"]:
            episodes += sum(map(len, show["seasons"].values()))
            kept.append(show)
    return kept, episodes


def _read_library_full(
    config,
    *,
    stream_cache: dict[str, tuple[str, str]] | None = None,
    fallback_cache: dict[str, tuple[str, str]] | None = None,
    watch: list | None = None,
):
    base = config["plex_url"].rstrip("/")
    base_roots = known_media_roots(config)
    tracking_prefixes = _tracking_prefixes(config)
    works = []
    episodes = 0
    cache_writes: dict[str, tuple[str, str]] = {}
    classifier = _ItemClassifier(tracking_prefixes, stream_cache, fallback_cache, cache_writes)

    with _session(config) as session:
        sections = _sections(session, base)
        section_summaries = [_section_summary(sec) for sec in sections]
        # One batch spans every section and both passes, so leftover movies ride with TV episodes.
        batch = _MetadataBatch(session, base, classifier)

        # First pass: list every section. TV episodes are only buffered, so the second pass
        # knows cross-library season counts for the same external ID.
        tv_sections: list[_TvSection] = []
        global_show_seasons: dict[str, set[str]] = defaultdict(set)
        for section, sec_info in zip(sections, section_summaries):
            sec_roots = [*base_roots, *sec_info["locations"]]
            if section["type"] == "movie":
                works += _read_movies(
                    session,
                    base,
                    section["key"],
                    sec_info,
                    sec_roots,
                    classifier=classifier,
                    batch=batch,
                    watch=watch,
                )
            else:
                shows = _read_show_headers(session, base, section["key"], sec_info)
                listed = _read_show_episodes(
                    session, base, section["key"], shows, global_show_seasons, watch
                )
                tv_sections.append(_TvSection(sec_roots, shows, listed))

        # Second pass: classify buffered TV episodes; a section's shows are final once its batch is flushed.
        for tv in tv_sections:
            _classify_tv_section(tv, global_show_seasons, classifier, batch)
            batch.flush(force=True)
            shows, count = _finish_shows(tv.shows)
            works += shows
            episodes += count

        batch.flush(force=True)

    return (
        works,
        {"sections": len(sections), "works": len(works), "episodes": episodes},
        section_summaries,
        cache_writes,
    )


def read_library(config):
    works, counts, _, _ = _read_library_full(config)
    return works, counts


# One row per playable Plex item. `parent_key` is the show for an episode and empty for a
# movie; `last` is the final episode number of a file that holds several.
_WATCH_SCHEMA = """
CREATE TABLE IF NOT EXISTS watch (
    server TEXT NOT NULL,
    rating_key TEXT NOT NULL,
    parent_key TEXT NOT NULL DEFAULT '',
    season INTEGER NOT NULL DEFAULT 0,
    episode INTEGER NOT NULL DEFAULT 0,
    last INTEGER NOT NULL DEFAULT 0,
    view_count INTEGER NOT NULL DEFAULT 0,
    view_offset INTEGER NOT NULL DEFAULT 0,
    duration INTEGER NOT NULL DEFAULT 0,
    last_viewed INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (server, rating_key)
);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL DEFAULT '');
"""

_PLEX_BASE_SCHEMA = """
CREATE TABLE IF NOT EXISTS library (
    server TEXT PRIMARY KEY, updated REAL DEFAULT 0, attempted REAL DEFAULT 0,
    error TEXT DEFAULT '', counts TEXT DEFAULT '{}', works TEXT DEFAULT '[]',
    sections TEXT DEFAULT '[]', schema_version INTEGER DEFAULT 0,
    config_hash TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS stream_cache (
    server TEXT NOT NULL,
    part_sig TEXT NOT NULL,
    tier TEXT NOT NULL,
    reason TEXT NOT NULL,
    updated REAL NOT NULL,
    PRIMARY KEY (server, part_sig)
);
""" + _WATCH_SCHEMA


def _migrate_plex_v2(conn):
    add_column_if_missing(conn, "library", "sections", "TEXT DEFAULT '[]'")
    add_column_if_missing(conn, "library", "schema_version", "INTEGER DEFAULT 0")


def _migrate_plex_v3(conn):
    add_column_if_missing(conn, "library", "config_hash", "TEXT DEFAULT ''")
    conn.execute(
        """CREATE TABLE IF NOT EXISTS stream_cache (
               server TEXT NOT NULL,
               part_sig TEXT NOT NULL,
               tier TEXT NOT NULL,
               reason TEXT NOT NULL,
               updated REAL NOT NULL,
               PRIMARY KEY (server, part_sig)
           )"""
    )


def _migrate_plex_v4(conn):
    for statement in _WATCH_SCHEMA.split(";"):
        if statement.strip():
            conn.execute(statement)


def _db(root):
    return open_migrated(
        plex_path(root),
        _PLEX_BASE_SCHEMA,
        migrations={2: _migrate_plex_v2, 3: _migrate_plex_v3, 4: _migrate_plex_v4},
        base_version=1,
        timeout=15,
    )


def _load_stream_caches(root, server) -> tuple[dict[str, tuple[str, str]], dict[str, tuple[str, str]]]:
    strict: dict[str, tuple[str, str]] = {}
    fallback: dict[str, tuple[str, str]] = {}
    try:
        with closing(_db(root)) as conn:
            for row in conn.execute(
                "SELECT part_sig, tier, reason FROM stream_cache WHERE server=?",
                (server,),
            ):
                sig = str(row["part_sig"])
                val = (str(row["tier"]), str(row["reason"]))
                strict[sig] = val
                parts = sig.rsplit("|", 1)
                if len(parts) == 2:
                    fallback.setdefault(parts[0], val)
    except sqlite3.Error:
        pass
    return strict, fallback


def _sync(root, config, server, cfg_hash, activity):
    failure = ""
    try:
        strict_cache, fallback_cache = _load_stream_caches(root, server)
        watch: list = []
        works, counts, sections, cache_writes = _read_library_full(
            config, stream_cache=strict_cache, fallback_cache=fallback_cache, watch=watch
        )
        machine = _machine(config)
        # Skip writing if a newer configuration already superseded this background sync.
        with _lock:
            latest = _latest_config_hash.get((str(root), server))
            if latest and latest != cfg_hash:
                return
        now = time.time()
        with closing(_db(root)) as conn, conn:
            conn.execute(
                """INSERT OR REPLACE INTO library(
                       server,updated,attempted,error,counts,works,sections,schema_version,config_hash
                   ) VALUES(?,?,?,'',?,?,?,?,?)""",
                (
                    server,
                    now,
                    now,
                    json.dumps(counts),
                    json.dumps(works, ensure_ascii=False),
                    json.dumps(sections, ensure_ascii=False),
                    PLEX_SCHEMA_VERSION,
                    cfg_hash,
                ),
            )
            if cache_writes:
                conn.executemany(
                    """INSERT OR REPLACE INTO stream_cache(server, part_sig, tier, reason, updated)
                       VALUES(?,?,?,?,?)""",
                    [(server, sig, t, r, now) for sig, (t, r) in cache_writes.items()],
                )
            # Prune stream_cache entries older than 30 days for this server.
            conn.execute(
                "DELETE FROM stream_cache WHERE server=? AND updated < ?",
                (server, now - 30 * 86400),
            )
            conn.execute("DELETE FROM watch WHERE server=?", (server,))
            conn.executemany(
                """INSERT OR REPLACE INTO watch(
                       server,rating_key,parent_key,season,episode,last,
                       view_count,view_offset,duration,last_viewed
                   ) VALUES(?,?,?,?,?,?,?,?,?,?)""",
                [(server, *row) for row in watch],
            )
            if machine:
                _meta_set(conn, "machine:" + server, machine)
        _watch_changed(root, server)
        with _works_cache_lock:
            for k in [k for k in _works_cache if k[0] == str(root) and k[1] == server]:
                _works_cache.pop(k, None)
            _works_cache[(str(root), server, now, cfg_hash)] = works
            while len(_works_cache) > 8:
                _works_cache.pop(next(iter(_works_cache)))
        note = f"已从 Plex 同步 {counts['sections']} 个媒体库、{counts['works']} 部作品和 {counts['episodes']} 集剧集"
        _apply_group_orders(root, config, works, sections, activity)
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError, sqlite3.Error) as exc:
        failure = (
            str(exc) if isinstance(exc, PlexError) else "Plex 媒体库同步未完成，请重试"
        )
        with closing(_db(root)) as conn, conn:
            conn.execute(
                """INSERT INTO library(server,error,attempted) VALUES(?,?,?)
                         ON CONFLICT(server) DO UPDATE SET error=excluded.error, attempted=excluded.attempted""",
                (server, failure, time.time()),
            )
        note = failure
    finally:
        with _lock:
            _running.discard((str(root), server))
            again = (str(root), server) in _again
            _again.discard((str(root), server))
    if activity:
        activity("plex_error" if failure else "plex_sync", note)
    if again and not failure:
        # Something reached Plex while this pass was already reading it.
        snapshot(root, config, force=True, activity=activity)


def _apply_group_orders(root, config, works, sections, activity):
    """按 TMDB 剧集组排集的片单，Plex 里的剧也改成同一个剧集组（见 plex_orders）。"""
    from . import plex_orders

    try:
        plex_orders.apply(root, config, works, sections, activity)
    except Exception:  # 改集序只是顺手的事，出错不能让这次同步失败。
        logging.getLogger(__name__).exception("调整 Plex 集序失败")


def _server_id(config) -> str:
    return hashlib.sha256(
        json.dumps(
            [config["plex_url"].rstrip("/"), config.get("plex_token", "")]
        ).encode()
    ).hexdigest()


def _watch_fields(row) -> tuple[int, int, int, int]:
    return (
        _safe_int(row.get("viewCount")),
        _safe_int(row.get("viewOffset")),
        _safe_int(row.get("duration")),
        _safe_int(row.get("lastViewedAt")),
    )


def _machine(config) -> str:
    """The server's own identifier, which a link into the Plex app needs."""
    try:
        with _session(config) as session:
            found = _read(session, config["plex_url"].rstrip("/"), "/identity")
    except PlexError:
        return ""
    value = str(found.get("machineIdentifier") or "")
    return value if re.fullmatch(r"[0-9A-Za-z-]{8,64}", value) else ""


def _meta_get(conn, key: str) -> str:
    row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return str(row[0]) if row else ""


def _meta_set(conn, key: str, value: str):
    conn.execute(
        "INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, value),
    )


def _watch_changed(root, server):
    with _watch_lock:
        _watch_generation[(str(root), server)] += 1


def watch_generation(root, config) -> int:
    """Changes whenever the stored watch state does; for followers of Plex progress."""
    if not config.get("plex_url"):
        return 0
    with _watch_lock:
        return _watch_generation[(str(root), _server_id(config))]


def _watch_entry(row) -> dict:
    duration = int(row["duration"])
    offset = int(row["view_offset"])
    return {
        "key": str(row["rating_key"]),
        "watched": int(row["view_count"]) > 0,
        # Plex keeps an offset only while an item is part-way through.
        "progress": round(min(offset / duration, 1), 3) if duration > 0 and offset > 0 else 0,
        "viewed": int(row["last_viewed"]),
    }


def watch_index(root, config) -> dict[str, dict]:
    """Watch state by Plex show or movie key: `{show: {(season, episode): entry}}`, and
    `{movie: {"movie": entry}}`. It belongs to the account whose token is configured."""
    if not config.get("plex_url"):
        return {}
    key = (str(root), _server_id(config))
    with _watch_lock:
        generation = _watch_generation[key]
        cached = _watch_cache.get(key)
    if cached and cached[0] == generation:
        return cached[1]
    index: dict[str, dict] = defaultdict(dict)
    try:
        with closing(_db(root)) as conn:
            for row in conn.execute("SELECT * FROM watch WHERE server=?", (key[1],)):
                entry = _watch_entry(row)
                if not row["parent_key"]:
                    index[str(row["rating_key"])]["movie"] = entry
                    continue
                first, last = int(row["episode"]), max(int(row["last"]), int(row["episode"]))
                for number in range(first, min(last, first + 50) + 1):
                    index[str(row["parent_key"])][(int(row["season"]), number)] = entry
    except sqlite3.Error:
        return {}
    index = dict(index)
    with _watch_lock:
        if _watch_generation[key] == generation:
            _watch_cache[key] = (generation, index)
            while len(_watch_cache) > 4:
                _watch_cache.pop(next(iter(_watch_cache)))
    return index


def machine(root, config) -> str:
    if not config.get("plex_url"):
        return ""
    try:
        with closing(_db(root)) as conn:
            return _meta_get(conn, "machine:" + _server_id(config))
    except sqlite3.Error:
        return ""


def web_base(config) -> str:
    """Where "open in Plex" links go. plex.tv's hosted app reaches a server through the
    account it is claimed by; a server kept off plex.tv is only reachable at its own address,
    as the browser sees it, which is not always the address this app talks to it on."""
    own = str((config or {}).get("plex_web_url") or "").strip().rstrip("/")
    return own + "/web/index.html" if own else "https://app.plex.tv/desktop/"


def open_url(machine_id: str, rating_key: str, base: str = "") -> str:
    """A link that opens one item in the Plex app; playback happens there, not here."""
    if not machine_id or not str(rating_key).isdecimal():
        return ""
    return (
        f"{base or web_base(None)}#!/server/{machine_id}"
        f"/details?key=%2Flibrary%2Fmetadata%2F{rating_key}"
    )


def _safe_json_list(raw) -> list:
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return []
    return data if isinstance(data, list) else []


def snapshot(root, config, *, force=False, with_works=False, activity=None, _again=True):
    if not config.get("plex_url"):
        return {
            "state": "unconfigured",
            "message": f"请先在{settings_path('plex_url')}连接 Plex 媒体服务器",
            **settings_metadata("plex_url"),
        }, []
    server = _server_id(config)
    cfg_hash = _config_hash(config)
    key = (str(root), server)
    now = time.time()
    cols = "updated,attempted,error,counts,sections,schema_version,config_hash"
    with closing(_db(root)) as conn:
        # works 是整个 Plex 媒体库的清单，可能有好几 MB：先只读小字段，内存里没有这一版时才去读它。
        row = conn.execute(
            f"SELECT {cols} FROM library WHERE server=?",
            (server,),
        ).fetchone()
        with _lock:
            _latest_config_hash[key] = cfg_hash
            syncing = key in _running
            stale_schema = bool(
                row
                and row["updated"]
                and not row["error"]
                and int(row["schema_version"] or 0) < PLEX_SCHEMA_VERSION
            )
            stale_config = bool(
                row
                and row["updated"]
                and not row["error"]
                and str(row["config_hash"] or "") != cfg_hash
            )
            due = (
                not row
                or stale_schema
                or stale_config
                or now - row["attempted"] >= (60 if row["error"] else _interval)
            )
            if not syncing and (force or due):
                syncing = True
                _running.add(key)
                threading.Thread(
                    target=_sync,
                    args=(root, dict(config), server, cfg_hash, activity),
                    daemon=True,
                    name="plex-library",
                ).start()
        error = row["error"] if row else ""
        state = "error" if error else "ready" if row and row["updated"] else "syncing"
        updated = float(row["updated"]) if row and row["updated"] else 0
        row_cfg_hash = str(row["config_hash"] or "") if row else ""
        status = {
            "state": state,
            "syncing": syncing,
            "updated": updated,
            "counts": json.loads(row["counts"]) if row else {},
            "sections": _safe_json_list(row["sections"]) if row else [],
            "message": error or ("正在读取 Plex 媒体库" if syncing else ""),
        }
        works = []
        if state == "ready" and with_works and row is not None:
            cache_key = (str(root), server, updated, row_cfg_hash)
            with _works_cache_lock:
                cached = _works_cache.get(cache_key)
            if cached is not None:
                works = cached
            else:
                # 按刚才读到的 updated 和 config_hash 去取，保证 works 和上面的状态出自同一次同步。
                found = conn.execute(
                    "SELECT works FROM library WHERE server=? AND updated=? AND config_hash IS ?",
                    (server, row["updated"], row["config_hash"]),
                ).fetchone()
                if found is None:
                    # 两次读取之间刚好同步完了一版：整个重读一遍。
                    if _again:
                        return snapshot(
                            root, config, with_works=True, activity=activity, _again=False
                        )
                    return status, []
                works = json.loads(found["works"])
                with _works_cache_lock:
                    _works_cache[cache_key] = works
                    while len(_works_cache) > 8:
                        _works_cache.pop(next(iter(_works_cache)))
    return status, works


@router.get("/plex/status", responses=returns(rs.PlexStatus))
def current(request: Request):
    lib = request.app.state.library
    return snapshot(lib.folder, lib.config(), activity=lib.record_activity)[0]


@router.post("/plex/sync")
def resync(request: Request):
    lib = request.app.state.library
    return snapshot(lib.folder, lib.config(), force=True, activity=lib.record_activity)[
        0
    ]


# ---- Webhooks -------------------------------------------------------------------
# Plex (with Plex Pass) can POST to a URL whenever something is played, finished or
# added. It cannot send a login, so the address itself carries a long random secret.
# A webhook is treated as a hint and nothing more: what it claims is never stored.
# The item it names is read again from Plex with the configured token, so the state
# shown here is always that account's, whoever pressed play.


def webhook_secret(root, *, rotate=False) -> str:
    with closing(_db(root)) as conn, conn:
        secret = "" if rotate else _meta_get(conn, "webhook_secret")
        if not secret:
            secret = secrets.token_urlsafe(24)
            _meta_set(conn, "webhook_secret", secret)
    return secret


def webhook_allowed(root, candidate: str) -> bool:
    if not 16 <= len(candidate) <= 128:
        return False
    try:
        with closing(_db(root)) as conn:
            secret = _meta_get(conn, "webhook_secret")
    except sqlite3.Error:
        return False
    return bool(secret) and hmac.compare_digest(secret.encode(), candidate.encode())


def _spawn(target, *args):
    threading.Thread(target=target, args=args, daemon=True, name="plex-webhook").start()


def request_sync(root, config, activity=None):
    """Read the library again now, or once more right after the pass already running."""
    if not config.get("plex_url"):
        return
    key = (str(root), _server_id(config))
    with _lock:
        if key in _running:
            _again.add(key)
            return
    snapshot(root, config, force=True, activity=activity)


# ---- Asking Plex to look at new files --------------------------------------------
# Plex notices a new file only when its own folder watcher fires, which often never
# happens on SMB/NFS shares, or at its next scheduled scan. After publishing, the
# folders that changed are handed to Plex for a partial scan, and the library is read
# again a little later so the episode turns "Plex 就绪" without waiting 15 minutes.

_scan_debounce = 5.0
_scan_followups = (30.0, 150.0)
# More folders than this in one section and a full section scan is cheaper.
_scan_max_paths = 8
_scan_lock = threading.Lock()
_scan_pending: dict[tuple[str, str], dict] = {}


def _plex_native(path: str, like: str) -> str:
    """Write `path` with the separators of `like`, a folder as Plex reported it."""
    return path.replace("/", "\\") if "\\" in like else path


def _join_native(prefix: str, rel_parts: list[str]) -> str:
    sep = "\\" if "\\" in prefix or _is_windows_path(prefix) else "/"
    return prefix.rstrip("/\\") + "".join(sep + part for part in rel_parts)


def _relative_parts(path: str, prefix: str) -> list[str] | None:
    canon, canon_prefix = canonical_path(path), canonical_path(prefix)
    if not path_under_prefix(canon, canon_prefix):
        return None
    raw = str(path).replace("\\", "/").rstrip("/")
    depth = len([p for p in canon_prefix.split("/") if p])
    return [p for p in raw.split("/") if p][depth:]


# ---- Plex 与本机的路径对照 -----------------------------------------------------------
# Plex 常常装在另一台机器上，经 SMB / NFS 读同一批文件：它报告 /Volumes/video/...，本机
# 看到的是 /volume1/video/...。对照不用设置，也不按目录名去猜：每个 Plex 媒体库抽几部
# 作品的文件，在本机的媒体库目录和它们的上一级下找结尾相同、真实存在的文件，对上的那一段
# 前缀就是对照。认领用它把 Plex 的文件换成本机路径（plex_import），入库后通知扫描用它把
# 本机的作品目录换成 Plex 看到的路径（scan_targets）。

_MOUNT_SAMPLES = 5


def local_file(path) -> Path | None:
    """本机真有这个文件（不是符号链接）时返回它。

    macOS 上的 Plex 可能报告分解形式（NFD）的文件名，NAS 上存的多半是组合形式（NFC），
    「が」「パ」这样的假名两种写法字节不同，所以两种写法都试一下。
    """
    raw = str(path)
    for text in dict.fromkeys(
        (raw, unicodedata.normalize("NFC", raw), unicodedata.normalize("NFD", raw))
    ):
        candidate = Path(text)
        try:
            if candidate.is_file() and not candidate.is_symlink():
                return candidate
        except (OSError, ValueError):
            continue
    return None


def _align_mount(plex_file: str, bases: list[Path]) -> tuple[str, str] | None:
    """在本机目录 ``bases`` 下找和 Plex 文件结尾相同的文件，返回 ``(Plex 前缀, 本机目录)``。

    结尾越长越可信，从最长的试起；最短也要带上文件所在的目录。同样长的结尾在几个目录下
    都有时，只认目录名和 Plex 那一侧相同的那个；还分不出来就不认。
    """
    parts = PurePosixPath(str(plex_file).replace("\\", "/")).parts
    for cut in range(1, len(parts) - 1):
        tail = parts[cut:]
        hits = [base for base in bases if local_file(base.joinpath(*tail))]
        if not hits:
            continue
        if len(hits) > 1:
            hits = [base for base in hits if base.name == parts[cut - 1]]
        return (str(PurePosixPath(*parts[:cut])), str(hits[0])) if len(hits) == 1 else None
    return None


def _work_file(work) -> str:
    """Plex 快照里这部作品的第一个文件。"""
    groups = [work.get("movie_parts")]
    for per_season in (work.get("season_ep_parts") or {}).values():
        if isinstance(per_season, dict):
            groups.extend(per_season.values())
    for parts in groups:
        for item in parts if isinstance(parts, list) else ():
            if isinstance(item, (list, tuple)) and item and item[0]:
                return str(item[0])
    return ""


def library_mounts(config, works) -> list[tuple[str, str]]:
    """Plex 的路径前缀在本机上对应的目录：``[(Plex 前缀, 本机目录)]``，前缀长的排前面。

    ``works`` 是 Plex 快照里的作品。每个媒体库最多抽 ``_MOUNT_SAMPLES`` 部，各拿一个文件。
    Plex 和本应用看到的路径一样，或者本机看不到 Plex 的文件时为空。
    """
    bases: list[Path] = []
    for key in ("tracking_root", "tv_root", "movie_root"):
        raw = str(config.get(key) or "").strip()
        if raw:
            for base in (Path(raw), Path(raw).parent):
                if base.parent != base and base not in bases:
                    bases.append(base)
    picked: Counter = Counter()
    votes: Counter = Counter()
    for work in works or ():
        section = str(work.get("section_key") or "")
        plex_file = _work_file(work)
        if not plex_file or picked[section] >= _MOUNT_SAMPLES:
            continue
        picked[section] += 1
        if local_file(plex_file) is None:
            found = _align_mount(plex_file, bases)
            if found:
                votes[found] += 1
    return sorted(votes, key=lambda pair: (-len(pair[0]), -votes[pair]))


def known_mounts(root, config, activity=None) -> list[tuple[str, str]]:
    """按上一次同步的 Plex 快照对出的路径对照；还没有快照、读不出来时为空。"""
    try:
        status, works = snapshot(root, config, with_works=True, activity=activity)
    except (sqlite3.Error, OSError, ValueError):
        return []  # 对照只是帮扫描少扫一点，读不出来照旧扫整个媒体库。
    return library_mounts(config, works) if status.get("state") == "ready" else []


def scan_targets(config, folders, sections, mounts=()) -> list[tuple[str, str | None]]:
    """Decide which Plex section to scan for each changed folder, and with which path.

    Returns (section key, path) pairs; a path of None scans the whole section. A folder
    Plex sees under the same path, under 「Plex 侧追番目录」, or under a prefix that
    ``mounts`` (see ``library_mounts``) pairs with a local folder, is scanned alone.
    Anything else falls back to scanning every section of the matching kind, because
    guessing a path could scan the wrong folder.
    """
    tracking_local = str(config.get("tracking_root") or config.get("tv_root") or "").strip()
    tracking_plex = str(config.get("plex_tracking_root") or "").strip()
    movie_root = str(config.get("movie_root") or "").strip()
    partial: dict[str, list[str]] = defaultdict(list)
    full: set[str] = set()
    for folder in dict.fromkeys(str(f) for f in folders if f):
        kind = "movie" if movie_root and path_under_prefix(folder, movie_root) else "show"
        candidates = [folder]
        if tracking_plex and tracking_local:
            rel = _relative_parts(folder, tracking_local)
            if rel is not None:
                candidates.insert(0, _join_native(tracking_plex, rel))
        for plex_prefix, local_prefix in mounts:
            rel = _relative_parts(folder, local_prefix)
            if rel is not None:
                candidates.append(_join_native(plex_prefix, rel))
        best = None
        for candidate in candidates:
            for sec in sections:
                if sec.get("type") != kind:
                    continue
                for loc in sec.get("locations") or []:
                    if path_under_prefix(candidate, loc) and (
                        best is None or len(canonical_path(loc)) > best[2]
                    ):
                        best = (sec["key"], _plex_native(candidate, loc), len(canonical_path(loc)))
            if best:
                break
        if best:
            if best[1] not in partial[best[0]]:
                partial[best[0]].append(best[1])
        else:
            full.update(sec["key"] for sec in sections if sec.get("type") == kind)
    targets: list[tuple[str, str | None]] = [(key, None) for key in sorted(full)]
    for key, paths in partial.items():
        if key in full:
            continue
        if len(paths) > _scan_max_paths:
            targets.append((key, None))
        else:
            targets.extend((key, path) for path in paths)
    return targets


def _refresh_section(session, base, section: str, path: str | None):
    try:
        with session.get(
            f"{base}/library/sections/{section}/refresh",
            params={"path": path} if path else None,
            allow_redirects=False,
            timeout=(5, 20),
        ) as res:
            if res.status_code in (401, 403):
                raise PlexError("Plex 拒绝了扫描请求，访问令牌需要是服务器管理员的令牌")
            if res.status_code != 200:
                raise PlexError(f"Plex 扫描请求返回 HTTP {res.status_code}")
    except (requests.RequestException, OSError):
        raise PlexError(f"无法连接 Plex，请检查网络、服务器状态及{settings_path('plex_url')}中的地址") from None


def scan_folders(config, folders, mounts=()) -> tuple[bool, str]:
    """Ask Plex to scan the given library folders now. Returns (ok, note)."""
    base = config["plex_url"].rstrip("/")
    try:
        with _session(config) as session:
            sections = [_section_summary(sec) for sec in _sections(session, base)]
            targets = scan_targets(config, folders, sections, mounts)
            if not targets:
                return False, "Plex 中没有可扫描的电影或剧集库"
            for section, path in targets:
                _refresh_section(session, base, section, path)
    except PlexError as exc:
        return False, f"未能通知 Plex 扫描新文件：{exc}"
    names = {sec["key"]: sec["title"] for sec in sections}
    whole = sorted({names.get(key, key) for key, path in targets if path is None})
    partial = [path for _, path in targets if path]
    parts = []
    if partial:
        shown = "、".join(PurePosixPath(p.replace("\\", "/")).name for p in partial[:3])
        parts.append(f"已请 Plex 扫描 {shown}" + (f" 等 {len(partial)} 个目录" if len(partial) > 3 else ""))
    if whole:
        parts.append(f"已请 Plex 扫描整个媒体库「{'」「'.join(whole)}」")
    return True, "；".join(parts)


def request_scan(root, config, folders, activity=None):
    """Queue a partial scan of `folders`; publishes close together share one request."""
    if not config.get("plex_url") or not config.get("plex_scan", True):
        return
    folders = [str(f) for f in folders if f]
    if not folders:
        return
    key = (str(root), _server_id(config))
    with _scan_lock:
        entry = _scan_pending.get(key)
        if entry is not None:
            entry["folders"].update(folders)
            entry["config"] = dict(config)
            entry["activity"] = activity
            return
        _scan_pending[key] = {
            "folders": set(folders),
            "config": dict(config),
            "activity": activity,
        }
    threading.Thread(
        target=_scan_worker, args=(root, key), daemon=True, name="plex-scan"
    ).start()


def _scan_worker(root, key):
    time.sleep(_scan_debounce)
    with _scan_lock:
        entry = _scan_pending.pop(key, None)
    if not entry:
        return
    config, activity = entry["config"], entry["activity"]
    mounts = known_mounts(root, config, activity)
    ok, note = scan_folders(config, sorted(entry["folders"]), mounts)
    if activity:
        activity("plex_scan" if ok else "plex_scan_error", note)
    if not ok:
        return
    for delay in _scan_followups:
        # Plex scans and matches in the background; read the library once it likely has.
        time.sleep(delay)
        request_sync(root, config, activity)


def refresh_item(root, config, rating_key: str) -> str:
    """Re-read one item's watch state. Returns "updated", "unknown" or "unavailable"."""
    if not config.get("plex_url") or not str(rating_key).isdecimal():
        return "unavailable"
    server = _server_id(config)
    try:
        with closing(_db(root)) as conn:
            known = conn.execute(
                "SELECT 1 FROM watch WHERE server=? AND rating_key=?", (server, rating_key)
            ).fetchone()
        if not known:
            return "unknown"
        with _session(config) as session:
            found = _read(
                session, config["plex_url"].rstrip("/"), f"/library/metadata/{rating_key}"
            )
        rows = found.get("Metadata")
        row = rows[0] if isinstance(rows, list) and rows and isinstance(rows[0], dict) else None
        if not row or str(row.get("ratingKey") or "") != rating_key:
            return "unavailable"
        with closing(_db(root)) as conn, conn:
            conn.execute(
                """UPDATE watch SET view_count=?, view_offset=?, duration=?, last_viewed=?
                   WHERE server=? AND rating_key=?""",
                (*_watch_fields(row), server, rating_key),
            )
    except (PlexError, sqlite3.Error):
        return "unavailable"
    _watch_changed(root, server)
    return "updated"


def handle_event(root, config, event: str, rating_key: str, activity=None):
    try:
        with closing(_db(root)) as conn, conn:
            _meta_set(
                conn, "webhook_last", json.dumps({"event": event, "at": time.time()})
            )
    except sqlite3.Error:
        pass
    if not config.get("plex_url"):
        return
    if event == "library.new":
        request_sync(root, config, activity)
    elif event.startswith("media.") and rating_key:
        if _webhook_settle:
            # Plex announces a stop slightly before the position is readable.
            time.sleep(_webhook_settle)
        if refresh_item(root, config, rating_key) == "unknown":
            request_sync(root, config, activity)


@router.get("/plex/webhook")
def webhook_info(request: Request):
    lib = request.app.state.library
    last = None
    with closing(_db(lib.folder)) as conn:
        try:
            last = json.loads(_meta_get(conn, "webhook_last") or "null")
        except ValueError:
            last = None
    return {
        "path": "/api/plex/webhook/" + webhook_secret(lib.folder),
        "connected": bool(lib.config().get("plex_url")),
        "last": last if isinstance(last, dict) else None,
    }


@router.post("/plex/webhook/rotate")
def webhook_rotate(request: Request):
    lib = request.app.state.library
    return {"path": "/api/plex/webhook/" + webhook_secret(lib.folder, rotate=True)}


@router.post("/plex/webhook/{secret}")
async def webhook(secret: str, request: Request):
    lib = request.app.state.library
    if not webhook_allowed(lib.folder, secret):
        raise HTTPException(404, "没有这个地址")
    try:
        size = int(request.headers.get("content-length") or 0)
    except ValueError:
        size = 0
    if size > _webhook_limit:
        raise HTTPException(413, "通知内容过大")
    try:
        kind = request.headers.get("content-type", "")
        if "multipart/form-data" in kind or "x-www-form-urlencoded" in kind:
            form = await request.form(max_files=2, max_fields=8)
            payload = json.loads(str(form.get("payload") or ""))
        else:
            body = await request.body()
            if len(body) > _webhook_limit:
                raise HTTPException(413, "通知内容过大")
            payload = json.loads(body)
        if not isinstance(payload, dict):
            raise ValueError
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(400, "无法识别的 Plex 通知") from None
    event = str(payload.get("event") or "")
    if not re.fullmatch(r"[a-z]+(\.[a-z]+){1,3}", event):
        raise HTTPException(400, "无法识别的 Plex 通知")
    meta = payload.get("Metadata")
    rating_key = str(meta.get("ratingKey") or "") if isinstance(meta, dict) else ""
    if not rating_key.isdecimal():
        rating_key = ""
    _spawn(handle_event, lib.folder, lib.config(), event, rating_key, lib.record_activity)
    return {"ok": True}
