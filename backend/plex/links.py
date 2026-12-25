"""打开 Plex 的链接：同步时存下的服务器标识、网页端地址、指向某个条目的链接。"""

import sqlite3
import threading

from ..db import change_stamp, plex_path
from .client import _server_id
from .store import _meta_get, database

_machine_lock = threading.Lock()
_machine_cache: dict[tuple[str, str], tuple[object, str]] = {}


def machine(root, config) -> str:
    if not config.get("plex_url"):
        return ""
    server = _server_id(config)
    db_path = plex_path(root)
    stamp = change_stamp(db_path)
    key = (str(root), server)
    if stamp is not None:
        with _machine_lock:
            cached = _machine_cache.get(key)
            if cached is not None and cached[0] == stamp:
                return cached[1]
    try:
        with database(root) as conn:
            value = _meta_get(conn, "machine:" + server)
    except sqlite3.Error:
        return ""
    if stamp is not None:
        with _machine_lock:
            _machine_cache[key] = (stamp, value)
            if len(_machine_cache) > 8:
                _machine_cache.pop(next(iter(_machine_cache)))
    return value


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
