"""片源分级：按文件名、音轨、字幕和容器判断一个条目的片源是 BD 还是 WEB，并给出依据。"""

import re
from dataclasses import dataclass
from pathlib import PurePosixPath

from ..media.ledger import classify_source_text, is_dvd_source, summarize_tier
from .paths import _in_tracking_root, canonical_path
from .rows import _accessible_media_groups, _safe_int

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
    "filename_dvd": 2,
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
        if is_dvd_source(raw_file, roots=roots):
            return "dvd", "filename_dvd"
        text_tier = classify_source_text(
            raw_file,
            roots=roots,
            allow_parent=allow_parent,
            allow_grandparent=allow_grandparent,
        )
        if text_tier in {"bd", "dvd", "web"}:
            return text_tier, f"filename_{text_tier}"
    return _classify_part_streams(media, part, allow_media_fallback=False)


def _summarize_tier_reason(pairs: list[tuple[str, str]]) -> tuple[str, str]:
    tiers = [t for t, _ in pairs]
    tier = summarize_tier(tiers) or "unknown"
    if tier == "mixed":
        return "mixed", "mixed"
    if tier in {"bd", "dvd", "web"}:
        matching = [r for t, r in pairs if t == tier and r and r != "unknown"]
        if matching:
            best = min(matching, key=lambda r: _REASON_PRIORITY.get(r, 90))
            return tier, best
        return tier, f"filename_{tier}"
    return "unknown", "unknown"


def _resolve_single_media_pairs(pairs: list[tuple[str, str]]) -> tuple[str, str]:
    """Resolve stacked parts (e.g. CD1/CD2) within ONE Media version into one (tier, reason)."""
    known = [(t, r) for t, r in pairs if t in {"bd", "dvd", "web", "mixed"}]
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
    stale_sigs: set[str] | None = None,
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
            if reason == "filename_dvd":  # 音轨再好也不是 BD，不用再读流信息。
                part_pairs.append(("dvd", "filename_dvd"))
                continue
            has_streams = bool(_valid_streams(part))
            strict_sig, fb_sig = _part_cache_sig(rating_key, part, updated_at)
            if (
                tier in {"bd", "dvd", "web"}
                and has_streams
                and reason
                not in {"tracking_root", "filename_bd", "filename_dvd", "filename_web", "plex_section"}
                and strict_sig
                and cache_writes is not None
            ):
                cache_writes[strict_sig] = (tier, reason)
            if tier == "unknown" and not has_streams:
                if stream_cache and strict_sig and strict_sig in stream_cache:
                    tier, reason = stream_cache[strict_sig]
                    # 超过 7 天仍在命中的缓存条目顺带续期，避免第 30 天全库缓存同时过期雪崩。
                    if stale_sigs and cache_writes is not None and strict_sig in stale_sigs:
                        cache_writes[strict_sig] = (tier, reason)
                elif use_fallback_cache and fallback_cache and fb_sig and fb_sig in fallback_cache:
                    tier, reason = fallback_cache[fb_sig]
            if tier == "unknown" and allow_media_fallback:
                tier, reason = _classify_part_streams(media, part, allow_media_fallback=True)
            if tier == "unknown" and not has_streams:
                media_needs_enrich = True
            part_pairs.append((tier, reason))
        m_tier, m_reason = _resolve_single_media_pairs(part_pairs)
        if m_tier == "unknown" and edition_tier in {"bd", "dvd", "web"}:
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


@dataclass(frozen=True)
class _ItemClassifier:
    """Source-tier classification options shared by every item of one library read."""

    tracking_prefixes: list[str]
    stream_cache: dict[str, tuple[str, str]] | None
    fallback_cache: dict[str, tuple[str, str]] | None
    cache_writes: dict[str, tuple[str, str]]
    stale_sigs: set[str] | None = None

    def from_listing(self, row, roots, part_dir_flags=None):
        """Classify a row as the section listing returned it."""
        return _classify_item_versions(
            row,
            roots=roots,
            tracking_prefixes=self.tracking_prefixes,
            part_dir_flags=part_dir_flags,
            stream_cache=self.stream_cache,
            cache_writes=self.cache_writes,
            stale_sigs=self.stale_sigs,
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
            stale_sigs=self.stale_sigs,
            use_fallback_cache=(fetched_row is None),
        )
