"""离线测试环境的 Mikan：虚构的番剧和字幕组、模拟的 RSS，以及推进时钟、放出新集的接口。

只在 ``create_app(mode="demo")`` 里用到（pytest 和 Playwright），正式环境不注册这里的接口。
"""

import hashlib
import json
import threading
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import quote
from xml.sax.saxutils import escape as xml_escape

from fastapi import APIRouter, HTTPException, Request

from ..schemas import requests as rq
from ..transfers.sources import digest
from ..transfers.torrents import TransferError

router = APIRouter()
_LOCK = threading.Lock()
_CATALOG = (
    ("9001", "星轨档案", "/art/cover-1.jpg"),
    ("9002", "星路观察局", "/art/cover-1.jpg"),
    ("9003", "轨道来信", "/art/cover-2.jpg"),
    ("9004", "潮汐电台", "/art/cover-3.jpg"),
    ("9005", "群青列车", "/art/cover-4.jpg"),
    ("9006", "雨后长街", "/art/cover-5.jpg"),
    ("9007", "零号天文台", "/art/cover-6.jpg"),
    ("9008", "轨道补录", "/art/cover-4.jpg"),
)
SUBGROUPS = (
    ("382", "喵萌奶茶屋"),
    ("370", "LoliHouse"),
    ("583", "ANi"),
)


def search_mikan(query):
    """``(id, title, poster)`` of the matching shows; an unknown name gets a made-up entry."""
    needle = query.casefold()
    hits = [show for show in _CATALOG if needle in show[1].casefold() or needle in show[0]]
    if hits:
        return hits
    made_up = str(9100 + (int(hashlib.sha1(query.encode()).hexdigest()[:4], 16) % 800))
    return [(made_up, query, "/art/cover-1.jpg")]


def releases(bid: str, group: str) -> list[tuple[str, str, str]]:
    """``(title, size, published)`` of a group's releases, newest first."""
    title = next((t for i, t, _ in _CATALOG if i == bid), "演示新番")
    entries = sorted(default_entries(title, group, 1), key=lambda e: e["pub"], reverse=True)
    return [
        (e["title"], f"{e['size'] / 1024**2:.1f} MB", e["pub"][:16].replace("T", " "))
        for e in entries
    ]


def _state_path(data_dir: Path | str) -> Path:
    return Path(data_dir) / "tracking-demo-state.json"


def _load_state(data_dir: Path | str) -> dict:
    path = _state_path(data_dir)
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_state(data_dir: Path | str, state: dict) -> None:
    path = _state_path(data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def _feed_key(feed_spec: dict, collection: dict | None = None) -> str:
    if collection and collection.get("id"):
        return f"col:{collection['id']}"
    if feed_spec.get("bangumi_id"):
        return f"mikan:{feed_spec['bangumi_id']}:{feed_spec.get('subgroup_id', '')}"
    if feed_spec.get("keyword"):
        return f"{feed_spec.get('type', 'dmhy')}:{feed_spec['keyword']}"
    return f"url:{digest(str(feed_spec.get('url', 'demo')))[:12]}"


def default_entries(title: str, group: str, season: int) -> list[dict]:
    """Initial demo feed showcasing E01/E02 hits, E02.5 recap skip, 720p skip, and batch skip."""
    return [
        {
            "ep": 1,
            "rev": 1,
            "title": f"[{group}][{title}][01][1080p][简日双语][WEB-DL]",
            "size": 420 * 1024 * 1024,
            "recipe": f"rss_ep:{season}:1:1",
            "pub": "2026-10-08T12:00:00+00:00",
        },
        {
            "ep": 2,
            "rev": 1,
            "title": f"[{group}][{title}][02][1080p][简日双语][WEB-DL]",
            "size": 435 * 1024 * 1024,
            "recipe": f"rss_ep:{season}:2:1",
            "pub": "2026-10-15T12:00:00+00:00",
        },
        {
            "ep": 2,
            "rev": 1,
            "special": True,
            "title": f"[{group}][{title}][02.5 总集篇][1080p][简日双语][WEB-DL]",
            "size": 310 * 1024 * 1024,
            "recipe": "",
            "pub": "2026-10-16T12:00:00+00:00",
        },
        {
            "ep": 1,
            "rev": 1,
            "title": f"[{group}][{title}][01][720p][简日双语][WEB-DL]",
            "size": 210 * 1024 * 1024,
            "recipe": "",
            "pub": "2026-10-08T12:05:00+00:00",
        },
        {
            "ep": 1,
            "rev": 1,
            "title": f"[{group}][{title}][01-02 合集][1080p][WEB-DL]",
            "size": 850 * 1024 * 1024,
            "recipe": "",
            "pub": "2026-10-15T12:10:00+00:00",
        },
    ]


def mutate_feed(
    data_dir: Path | str,
    collection: dict,
    *,
    action: str,
    group: str = "喵萌奶茶屋",
    episode: int | None = None,
    fin: bool = False,
    season: int | None = None,
    custom_entries: list[dict] | None = None,
) -> list[dict]:
    """Advance or customize the offline demo RSS feed for a collection."""
    title = collection["work"]["title"]
    targets = collection.get("targets") or []
    eff_season = (
        int(season)
        if season is not None
        else int(next((t.get("season", 1) for t in targets if t.get("season") is not None), 1))
    )
    key = _feed_key({}, collection)
    with _LOCK:
        state = _load_state(data_dir)
        entries = list(state.get(key) or default_entries(title, group, eff_season))
        if action == "reset":
            entries = default_entries(title, group, eff_season)
        elif action == "set" and custom_entries is not None:
            entries = list(custom_entries)
        elif action == "v2":
            ep_num = int(episode or 2)
            entries.append(
                {
                    "ep": ep_num,
                    "rev": 2,
                    "title": f"[{group}][{title}][{ep_num:02d}v2][1080p][简日双语][WEB-DL]",
                    "size": 438 * 1024 * 1024,
                    "recipe": f"rss_ep:{eff_season}:{ep_num}:2",
                    "pub": datetime.now(UTC).isoformat(timespec="seconds"),
                }
            )
        elif action == "next_episode":
            existing_eps = [
                int(e["ep"])
                for e in entries
                if e.get("recipe") and not e.get("special")
            ]
            ep_num = int(episode) if episode is not None else (max(existing_eps, default=0) + 1)
            fin_tag = " FIN" if fin else ""
            entries.append(
                {
                    "ep": ep_num,
                    "rev": 1,
                    "title": f"[{group}][{title}][{ep_num:02d}{fin_tag}][1080p][简日双语][WEB-DL]",
                    "size": 440 * 1024 * 1024,
                    "recipe": f"rss_ep:{eff_season}:{ep_num}:1",
                    "pub": datetime.now(UTC).isoformat(timespec="seconds"),
                }
            )
        elif action == "fin":
            total = int(episode or len(targets) or 6)
            existing_eps = {
                int(e["ep"])
                for e in entries
                if e.get("recipe") and not e.get("special")
            }
            for ep_num in range(1, total + 1):
                if ep_num in existing_eps and ep_num < total:
                    continue
                if ep_num in existing_eps and ep_num == total:
                    # Add FIN marker item for final episode if not already marked FIN
                    if any(
                        int(e.get("ep", 0)) == total and "FIN" in e.get("title", "")
                        for e in entries
                    ):
                        continue
                fin_tag = " FIN" if ep_num == total else ""
                entries.append(
                    {
                        "ep": ep_num,
                        "rev": 1,
                        "title": f"[{group}][{title}][{ep_num:02d}{fin_tag}][1080p][简日双语][WEB-DL]",
                        "size": 442 * 1024 * 1024,
                        "recipe": f"rss_ep:{eff_season}:{ep_num}:1",
                        "pub": datetime.now(UTC).isoformat(timespec="seconds"),
                    }
                )
        state[key] = entries
        _save_state(data_dir, state)
        return entries


def build_rss_xml(entries: list[dict], base: str, channel_title: str) -> bytes:
    parts = [
        '<?xml version="1.0" encoding="utf-8"?>',
        '<rss version="2.0" xmlns:hoshi="https://hoshi.local/ns">',
        "<channel>",
        f"<title>{xml_escape(channel_title)}</title>",
    ]
    for idx, entry in enumerate(entries):
        title = entry["title"]
        ih = entry.get("infohash") or hashlib.sha1(
            f"demo-rss:{title}:{entry.get('recipe', '')}".encode()
        ).hexdigest()
        magnet = f"magnet:?xt=urn:btih:{ih}&dn={quote(title)}"
        guid = entry.get("guid") or f"demo-guid-{ih[:16]}-{idx}"
        size = int(entry.get("size") or 420 * 1024 * 1024)
        pub = entry.get("pub") or "2026-10-15T12:00:00+00:00"
        recipe = entry.get("recipe") or ""
        parts.append("<item>")
        parts.append(f"<guid isPermaLink=\"false\">{xml_escape(guid)}</guid>")
        parts.append(f"<link>{xml_escape(base + '/Home/Episode/' + ih)}</link>")
        parts.append(f"<title>{xml_escape(title)}</title>")
        parts.append(
            f'<torrent xmlns="https://mikanani.me/0.1/">'
            f"<link>{xml_escape(base + '/Home/Episode/' + ih)}</link>"
            f"<contentLength>{size}</contentLength>"
            f"<pubDate>{xml_escape(pub)}</pubDate>"
            f"</torrent>"
        )
        parts.append(
            f'<enclosure type="application/x-bittorrent" length="{size}" url="{xml_escape(magnet)}" />'
        )
        if recipe:
            parts.append(f"<hoshi:recipe>{xml_escape(recipe)}</hoshi:recipe>")
        parts.append("</item>")
    parts.append("</channel></rss>")
    return "\n".join(parts).encode("utf-8")


def feed_xml(feed_spec, base, data_dir, work, collection) -> bytes:
    """The RSS a subscription reads: what a test put out, or the default few episodes."""
    title = (
        (work or {}).get("title")
        or (collection or {}).get("work", {}).get("title")
        or feed_spec.get("keyword")
        or "演示新番"
    )
    group = str(feed_spec.get("subgroup_name") or "").strip() or dict(SUBGROUPS).get(
        str(feed_spec.get("subgroup_id") or ""), "喵萌奶茶屋"
    )
    targets = (collection or {}).get("targets") or []
    season = int(next((t.get("season", 1) for t in targets if t.get("season") is not None), 1))
    entries = None
    if data_dir is not None:
        with _LOCK:
            entries = _load_state(data_dir).get(_feed_key(feed_spec, collection))
    if entries is None:
        entries = default_entries(title, group, season)
    return build_rss_xml(entries, base, f"Mikan Demo - {title}")


@router.post("/demo/tracking/advance")
def demo_tracking_advance(request: Request, payload: rq.DemoTrackingAdvance):
    from . import service  # service 经 feeds 引用本模块。

    body = payload.raw()
    library = request.app.state.library
    action = str(body.get("action") or "next_episode").strip()
    cid = body.get("collection_id")
    result: dict = {"action": action}

    if action == "reset_clock":
        if hasattr(library.clock, "reset"):
            library.clock.reset()
        elif hasattr(library.clock, "advance"):
            pass
        result["now"] = library.clock.now()
        result["utcnow"] = library.clock.utcnow()
        return result

    if action == "advance_clock":
        seconds = float(body.get("seconds") or 0) + float(body.get("days") or 0) * 86400.0
        if not hasattr(library.clock, "advance"):
            raise HTTPException(409, "当前时钟不支持时间推演")
        library.clock.advance(seconds)
        result["now"] = library.clock.now()
        result["utcnow"] = library.clock.utcnow()
        if cid:
            sub = service.get_subscription(library, str(cid), include_items=False)
            if sub:
                result["completion"] = service.evaluate_completion(
                    library, sub, library.collection(str(cid))
                )
        return result

    if not cid:
        raise HTTPException(422, "需要指定 collection_id")
    collection = library.collection(str(cid))
    sub = service.get_subscription(library, str(cid), include_items=False)
    group = str(body.get("group") or "").strip()
    if not group and sub and sub.get("feeds"):
        group = str(sub["feeds"][0].get("subgroup_name") or "").strip()
    group = group or "喵萌奶茶屋"

    try:
        entries = mutate_feed(
            library.folder,
            collection,
            action=action,
            group=group,
            episode=body.get("episode"),
            fin=bool(body.get("fin", False)),
            custom_entries=body.get("entries"),
        )
    except TransferError as exc:
        raise HTTPException(exc.status, exc.message) from None

    result["entries_count"] = len(entries)
    if body.get("poll", True) and sub:
        result["poll"] = request.app.state.rss_poller.poll_now(str(cid))
    if body.get("run_worker"):
        library._work_once()
        result["collection"] = library.collection(str(cid))
    return result
