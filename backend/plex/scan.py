"""请 Plex 扫描刚入库的目录：算出该扫哪个媒体库的哪条路径，合并相近的请求，扫完再读一遍媒体库。"""

import sqlite3
import threading
import time
from collections import defaultdict
from pathlib import PurePosixPath

import requests

from ..settings_ui import settings_path
from . import sync
from .client import PlexError, _section_summary, _sections, _server_id, _session
from .mounts import library_mounts
from .paths import _join_native, _plex_native, _relative_parts, canonical_path, path_under_prefix
from .sync import request_sync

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


_mounts_lock = threading.Lock()
_mounts_cache: dict[tuple, tuple[float, list[tuple[str, str]]]] = {}
_MOUNTS_TTL = 300.0


def known_mounts(root, config) -> list[tuple[str, str]]:
    """按上一次同步的 Plex 快照对出的路径对照；还没有快照、读不出来时为空。"""
    try:
        # 扫描经过防抖，手里的配置可能已经过期。查路径对照不能覆盖新设置排队的同步。
        status, works = sync.snapshot(root, config, with_works=True, cached_only=True)
    except (sqlite3.Error, OSError, ValueError):
        return []  # 对照只是帮扫描少扫一点，读不出来照旧扫整个媒体库。
    if status.get("state") != "ready":
        return []
    key = (
        str(root),
        _server_id(config),
        status.get("updated"),
        sync._config_hash(config),
    )
    now = time.monotonic()
    with _mounts_lock:
        cached = _mounts_cache.get(key)
        if cached is not None and now - cached[0] < _MOUNTS_TTL:
            return cached[1]
    mounts = library_mounts(config, works)
    with _mounts_lock:
        _mounts_cache[key] = (now, mounts)
        if len(_mounts_cache) > 8:
            _mounts_cache.pop(next(iter(_mounts_cache)))
    return mounts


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


def _scan_folders_detail(config, folders, mounts=()) -> tuple[bool, str, set[str]]:
    """Ask Plex to scan the given library folders now. Returns (ok, note, scanned_section_keys)."""
    base = config["plex_url"].rstrip("/")
    try:
        with _session(config) as session:
            sections = [_section_summary(sec) for sec in _sections(session, base)]
            targets = scan_targets(config, folders, sections, mounts)
            if not targets:
                return False, "Plex 中没有可扫描的电影或剧集库", set()
            for section, path in targets:
                _refresh_section(session, base, section, path)
    except PlexError as exc:
        return False, f"未能通知 Plex 扫描新文件：{exc}", set()
    names = {sec["key"]: sec["title"] for sec in sections}
    whole = sorted({names.get(key, key) for key, path in targets if path is None})
    partial = [path for _, path in targets if path]
    parts = []
    if partial:
        shown = "、".join(PurePosixPath(p.replace("\\", "/")).name for p in partial[:3])
        parts.append(f"已请 Plex 扫描 {shown}" + (f" 等 {len(partial)} 个目录" if len(partial) > 3 else ""))
    if whole:
        parts.append(f"已请 Plex 扫描整个媒体库「{'」「'.join(whole)}」")
    return True, "；".join(parts), {key for key, _ in targets}


def scan_folders(config, folders, mounts=()) -> tuple[bool, str]:
    """Ask Plex to scan the given library folders now. Returns (ok, note)."""
    ok, note, _ = _scan_folders_detail(config, folders, mounts)
    return ok, note


class _ScanCoordinator:
    """每个 (数据目录, Plex 服务器) 仅保留一个防抖与跟进同步协调器。

    连续入库多个目录时合并扫描并重置唯一一组跟进同步定时器，避免每 5 秒新开线程叠加全库重读风暴。
    """

    def __init__(self, root, key):
        self.root = root
        self.key = key
        self.folders: set[str] = set()
        self.config: dict = {}
        self.activity = None
        self.first_queued: float | None = None
        self.scan_due: float | None = None
        self.followup_dues: list[float] = []
        self.followup_sections: set[str] | None = None
        self.event = threading.Event()
        self.running = False

    def enqueue(self, config, folders, activity):
        now = time.monotonic()
        debounce = max(0.0, float(_scan_debounce))
        if self.first_queued is None:
            self.first_queued = now
        self.folders.update(folders)
        self.config = dict(config)
        self.activity = activity
        # 滑动合并短时间内的连续入库，最多延后 3 倍防抖窗口，防止持续写入把扫描饿死。
        cap = self.first_queued + max(debounce * 3.0, debounce)
        self.scan_due = min(now + debounce, cap)
        # 新目录将触发新一轮扫描，取消旧一轮尚未执行的跟进同步。
        self.followup_dues.clear()
        self.event.set()

    def run(self):
        while True:
            with _scan_lock:
                next_due = None
                if self.folders and self.scan_due is not None:
                    next_due = self.scan_due
                if self.followup_dues:
                    first_followup = self.followup_dues[0]
                    next_due = first_followup if next_due is None else min(next_due, first_followup)
                if next_due is None:
                    self.running = False
                    if _scan_coordinators.get(self.key) is self:
                        _scan_coordinators.pop(self.key, None)
                    return
                wait = next_due - time.monotonic()
                if wait > 0:
                    self.event.clear()
            if wait > 0:
                self.event.wait(timeout=wait)
                continue

            now = time.monotonic()
            folders = None
            followup_sync = False
            with _scan_lock:
                if self.folders and self.scan_due is not None and now >= self.scan_due:
                    folders = sorted(self.folders)
                    self.folders.clear()
                    self.scan_due = None
                    self.first_queued = None
                    self.followup_dues.clear()
                    config, activity = self.config, self.activity
                elif self.followup_dues and now >= self.followup_dues[0]:
                    self.followup_dues.pop(0)
                    followup_sync = True
                    config, activity = self.config, self.activity

            if folders is not None:
                mounts = known_mounts(self.root, config)
                if scan_folders is _ORIG_SCAN_FOLDERS:
                    ok, note, scanned_sections = _scan_folders_detail(config, folders, mounts)
                else:
                    ok, note = scan_folders(config, folders, mounts)
                    scanned_sections = set()
                if activity:
                    activity("plex_scan" if ok else "plex_scan_error", note)
                if ok and _scan_followups:
                    with _scan_lock:
                        # 若扫描期间又收到新目录，留待下一轮扫描后再排跟进同步。
                        if not self.folders:
                            t = time.monotonic()
                            dues = []
                            for delay in _scan_followups:
                                t += max(0.0, float(delay))
                                dues.append(t)
                            self.followup_dues = dues
                            self.followup_sections = scanned_sections or None
            elif followup_sync:
                with _scan_lock:
                    target_sections = self.followup_sections
                if target_sections and request_sync is _ORIG_REQUEST_SYNC:
                    request_sync(self.root, config, activity, sections=target_sections)
                else:
                    request_sync(self.root, config, activity)


_ORIG_SCAN_FOLDERS = scan_folders
_ORIG_REQUEST_SYNC = request_sync
_scan_coordinators: dict[tuple[str, str], _ScanCoordinator] = {}


def request_scan(root, config, folders, activity=None):
    """Queue a partial scan of `folders`; publishes close together share one request."""
    if not config.get("plex_url") or not config.get("plex_scan", True):
        return
    folders = [str(f) for f in folders if f]
    if not folders:
        return
    key = (str(root), _server_id(config))
    start_thread = False
    with _scan_lock:
        coord = _scan_coordinators.get(key)
        if coord is None or not coord.running:
            coord = _ScanCoordinator(root, key)
            coord.running = True
            _scan_coordinators[key] = coord
            start_thread = True
        coord.enqueue(config, folders, activity)
    if start_thread:
        threading.Thread(
            target=coord.run, daemon=True, name="plex-scan"
        ).start()
