"""和 Plex 服务器说话：建会话、读一页 JSON、列媒体库和分页条目、批量补读元数据、测试连接、认出是哪台服务器。"""

import hashlib
import json
import re

import requests

from ..settings_ui import settings_metadata, settings_path

_batch = 200
_max_response = 32 * 1024 * 1024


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


def _server_id(config) -> str:
    return hashlib.sha256(
        json.dumps(
            [config["plex_url"].rstrip("/"), config.get("plex_token", "")]
        ).encode()
    ).hexdigest()


def _machine(config) -> str:
    """The server's own identifier, which a link into the Plex app needs."""
    try:
        with _session(config) as session:
            found = _read(session, config["plex_url"].rstrip("/"), "/identity")
    except PlexError:
        return ""
    value = str(found.get("machineIdentifier") or "")
    return value if re.fullmatch(r"[0-9A-Za-z-]{8,64}", value) else ""
