"""打开 Plex 的链接：同步时存下的服务器标识、网页端地址、指向某个条目的链接。"""

import sqlite3
from contextlib import closing

from .client import _server_id
from .store import _db, _meta_get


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
