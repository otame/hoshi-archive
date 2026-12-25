"""路径的规范写法与比较：Windows 路径不分大小写，POSIX 路径分；以及按 Plex 那一侧的写法拼路径。"""

import re
from functools import lru_cache

from ..media.ledger import _is_windows_path


@lru_cache(maxsize=8192)
def _canonical_path_str(raw: str) -> str:
    norm = raw.replace("\\", "/")
    is_unc = norm.startswith("//")
    if is_unc:
        norm = "//" + re.sub(r"/+", "/", norm[2:])
    else:
        norm = re.sub(r"/+", "/", norm)
    if len(norm) > 1 and not (len(norm) == 3 and norm[1:3] == ":/"):
        norm = norm.rstrip("/")
    return norm.casefold() if _is_windows_path(norm) else norm


def canonical_path(path_str: str) -> str:
    """Normalize slashes cleanly; fold case ONLY on Windows drive/UNC paths (preserve POSIX case)."""
    raw = str(path_str or "").strip()
    return _canonical_path_str(raw) if raw else ""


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
