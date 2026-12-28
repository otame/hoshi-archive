"""Plex 报告的路径和本机看到的路径怎么对上：两边读同一批文件时，各自的路径前缀。"""

import os
import unicodedata
from collections import Counter
from pathlib import Path, PurePosixPath

# ---- Plex 与本机的路径对照 -----------------------------------------------------------
# Plex 常常装在另一台机器上，经 SMB / NFS 读同一批文件：它报告 /Volumes/video/...，本机
# 看到的是 /volume1/video/...。对照不用设置，也不按目录名去猜：每个 Plex 媒体库抽几部
# 作品的文件，在本机的媒体库目录和它们的上一级下找结尾相同、真实存在的文件，对上的那一段
# 前缀就是对照。认领用它把 Plex 的文件换成本机路径（plex_import），入库后通知扫描用它把
# 本机的作品目录换成 Plex 看到的路径（scan_targets）。

_MOUNT_SAMPLES = 5


def _disk_spelling(path: Path) -> Path:
    # macOS 上 NFD 路径也能打开 NFC 文件。只在两种写法不同时查目录，
    # 保留磁盘上的原名，避免在区分两者的卷上认领另一个同名文件。
    if unicodedata.is_normalized("NFC", str(path)):
        return path
    parts = list(path.parts)
    for i, name in enumerate(parts):
        composed = unicodedata.normalize("NFC", name)
        if name == composed:
            continue
        try:
            names = os.listdir(Path(*parts[:i]))
        except OSError:
            continue
        if name not in names and composed in names:
            parts[i] = composed
    found = Path(*parts)
    return found if not found.is_symlink() and found.samefile(path) else path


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
                return _disk_spelling(candidate)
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
    roots = [config.get(key) for key in ("tracking_root", "tv_root", "movie_root")]
    for entry in [*roots, *config.get("extra_tv_roots", [])]:
        raw = str(entry or "").strip()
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
