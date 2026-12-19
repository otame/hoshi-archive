"""Plex 返回的一行条目里有什么：外部编号、还在的文件、观看字段。"""

import math
import re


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


def _watch_fields(row) -> tuple[int, int, int, int]:
    return (
        _safe_int(row.get("viewCount")),
        _safe_int(row.get("viewOffset")),
        _safe_int(row.get("duration")),
        _safe_int(row.get("lastViewedAt")),
    )
