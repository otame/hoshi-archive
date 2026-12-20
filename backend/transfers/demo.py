"""Offline releases and tiny local media, kept separate from live download roots."""

import hashlib
import os
import re
import shutil
import uuid
from datetime import date, timedelta
from pathlib import Path
from urllib.parse import quote

from ..catalog import fixtures
from ..settings_ui import settings_path
from .sources import make_item
from .torrents import TransferError

ASS = """[Script Info]
ScriptType: v4.00+
[V4+ Styles]
Format: Name,Fontname,Fontsize,PrimaryColour,SecondaryColour,OutlineColour,BackColour,Bold,Italic,Underline,StrikeOut,ScaleX,ScaleY,Spacing,Angle,BorderStyle,Outline,Shadow,Alignment,MarginL,MarginR,MarginV,Encoding
Style: Default,Arial,20,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2,0,2,10,10,10,1
[Events]
Format: Layer,Start,End,Style,Name,MarginL,MarginR,MarginV,Effect,Text
Dialogue: 0,0:00:00.00,0:00:02.00,Default,,0,0,0,,{first}
Dialogue: 0,0:00:02.00,0:00:03.90,Default,,0,0,0,,{last}
"""


def _numbers(collection, season):
    """Episodes a demo pack carries: the chosen season's own for the scraped showcase,
    the fixed dozen the fictional test records are built around otherwise."""
    if fixtures.pack() != "showcase":
        return list(range(1, 13)), [12, 13]
    chosen = sorted(
        {
            int(t["episode"])
            for t in collection.get("targets") or []
            if t.get("season") == season and t.get("episode")
        }
    ) or list(range(1, 13))
    return chosen, chosen[-2:]


def _span(numbers):
    return f"{numbers[0]:02d}-{numbers[-1]:02d}"


_RELEASED = "2026-04-10T10:00:00+00:00"


def release_date(collection):
    """演示发行包的发布时间：片单最后一集播出的第二天，不早于固定的那一天。

    真实片源的 BD 包总在播完之后才发布，自动洗版也按这一点核对，演示数据不能反过来。
    """
    days = [str(t.get("date") or "")[:10] for t in collection.get("targets") or []]
    days = [d for d in days if re.fullmatch(r"\d{4}-\d{2}-\d{2}", d)]
    if not days:
        return _RELEASED
    after = date.fromisoformat(max(days)) + timedelta(days=1)
    return max(_RELEASED, f"{after.isoformat()}T10:00:00+00:00")


def _alternatives(query):
    """把合并的搜索词拆回各个名字：Nyaa 的「("A"|"B") BDRip」，dmhy 的「A|B BDRip」。"""
    quoted = re.findall(r'"([^"]+)"', query)
    head = query.split()[0] if query.split() else ""
    return quoted or (head.split("|") if "|" in head else [query])


def search(collection, source, query, page):
    work = collection["work"]
    aliases = [work["title"], work.get("original_title", ""), *work.get("aliases", [])]
    if not any(
        part and part.casefold() in str(a).casefold()
        for part in _alternatives(query)
        for a in aliases
        if a
    ):
        return [], False
    if source == "u2":
        raise TransferError(
            "CONFIG_REQUIRED", f"演示环境未连接 U2，真实连接可以在{settings_path('u2_indexer')}配置",
            field="u2_indexer",
        )
    season = next(
        (
            t.get("season", 1)
            for t in collection["targets"]
            if t.get("season") is not None
        ),
        1,
    )
    part = "MOVIE" if work["kind"] == "movie" else f"S{season:02d}"
    seasons = sorted({t.get("season") for t in collection["targets"] if t.get("season") is not None})
    if len(seasons) > 1:
        season = next(s for s in seasons if s)
        part = "+".join(f"S{s:02d}" for s in seasons)
    whole, tail = (_span(numbers) for numbers in _numbers(collection, season))
    packs = [
        ("full", whole, "BDRip"),
        ("web", whole, "WEB-DL"),
        ("raw", whole, "RAW"),
    ]
    if page == 1:
        packs = [("archive", tail, "BD Remux")]
        if (collection.get("policy") or {}).get("season_pack"):
            packs.append(("complete", whole, "BD Remux"))
    elif page > 1:
        return [], False
    rows = []
    for recipe, span, kind in packs:
        digest_id = hashlib.sha1(
            f"{work['title']}:{part}:{recipe}".encode()
        ).hexdigest()
        episodes = "" if work["kind"] == "movie" else f" [{span}]"
        title = f"[Orbit] {work['title']} {part}{episodes} [{kind} 1080p HEVC 10bit]"
        magnet = "magnet:?xt=urn:btih:" + digest_id + "&dn=" + quote(title)
        route = (
            f"/view/{int(digest_id[:7], 16)}"
            if source == "nyaa"
            else f"/topics/view/{int(digest_id[:7], 16)}.html"
        )
        row = make_item(
            source,
            title,
            route,
            magnet,
            digest_id,
            (28 if recipe == "full" else 11) * 1024**3,
            18 if recipe == "full" else None,
            release_date(collection),
        )
        row["_recipe"] = recipe
        row["_season"] = ",".join(map(str, seasons)) if len(seasons) > 1 else season
        rows.append(row)
    return rows, page == 0


def web_search(collection, source, query, page):
    """同一字幕组的整包、单集和修订版。第二个蜜柑组只有散集。"""
    from ..tracking.feeds import _DEMO_SUBGROUPS

    if page:
        return [], False
    title = collection["work"]["title"]
    if source == "mikan":
        group = dict(_DEMO_SUBGROUPS).get(query.split(":")[1], "演示字幕组")
    else:
        if not search(collection, source, query, 0)[0]:
            return [], False
        group = "喵萌奶茶屋"
    targets = collection["targets"]
    season = targets[0]["season"]
    rows = []

    def add(name, label, recipe, size):
        prefix = f" S{season:02d}" if season is not None else ""
        release = f"[{name}] {title}{prefix} [{label}] [1080p][简体内嵌]"
        ident = hashlib.sha1(release.encode()).hexdigest()
        detail = {"mikan": "/Home/Episode/", "dmhy": "/topics/view/", "nyaa": "/view/"}[source]
        item = make_item(
            source, release, detail + ident, "magnet:?xt=urn:btih:" + ident + "&dn=" + quote(release),
            size=size, seeds=12, published=release_date(collection),
        )
        rows.append({**item, "_recipe": recipe, "_season": season or 1})

    if collection["work"]["kind"] == "movie":
        add(group, "WEB-DL", "web_archive", 2 * 1024**3)
        return rows, False
    numbers = sorted(t["episode"] for t in targets)
    if group != "LoliHouse" and len(numbers) > 1:
        add(group, _span(numbers) + " 合集", "web_archive", len(numbers) * 480 * 1024**2)
    for ep in range(1, len(numbers) + 1):
        add(group, f"{ep:02d}", f"rss_ep:{season}:{ep}:1", 480 * 1024**2)
    add(group, "01v2", f"rss_ep:{season}:1:2", 481 * 1024**2)
    if source != "mikan":
        add("ANi", "01", f"rss_ep:{season}:1:1", 350 * 1024**2)
    return rows, False


def _write_mkv_variant(fixture: Path, dest: Path, revision: int) -> None:
    """Create a valid Matroska copy whose bytes differ deterministically per revision."""
    raw = fixture.read_bytes()
    if int(revision) > 1:
        tag = f"HOSHI-REV-{int(revision)}".encode("ascii")
        # Append a valid top-level EBML Void element (ID 0xEC, VINT size 0x80|len, payload).
        raw = raw + b"\xec" + bytes([0x80 | len(tag)]) + tag
    dest.write_bytes(raw)


def materialize(data_dir, row, collection):
    recipe = row["recipe"]
    if not recipe:
        return []
    fixture = Path(__file__).resolve().parents[1] / "media" / "fixtures" / "sample.mkv"
    if not fixture.is_file():
        raise TransferError("DEMO_MEDIA_MISSING", "演示媒体夹具不可读", 503)
    folder = Path(data_dir).resolve() / "downloads" / row["id"]
    folder.mkdir(parents=True, exist_ok=True)
    files = []

    def write_once(dest, producer):
        if not dest.exists():
            tmp = folder / (".creating-" + uuid.uuid4().hex)
            try:
                producer(tmp)
                os.replace(tmp, dest)
            finally:
                tmp.unlink(missing_ok=True)
        files.append(dest)

    if recipe.startswith("rss_ep:"):
        parts = recipe.split(":")
        season = int(parts[1]) if len(parts) > 1 and parts[1].isdecimal() else 1
        ep_num = int(parts[2]) if len(parts) > 2 and parts[2].isdecimal() else 1
        rev = int(parts[3]) if len(parts) > 3 and parts[3].isdecimal() else 1
        variant = parts[4] if len(parts) > 4 else ""
        group = (row.get("release_group") or "喵萌奶茶屋").strip()
        group_safe = re.sub(r"[^\w .-]", "_", group) or "DemoSub"
        release_name = (
            collection["work"].get("original_title") or collection["work"]["title"]
        )
        release_name = re.sub(r"[^\w .-]", "_", release_name)
        rev_suffix = f"v{rev}" if rev > 1 else ""
        stem = f"[{group_safe}][{release_name}][{ep_num:02d}{rev_suffix}][1080p][WEB-DL]"
        ext = ".mp4" if variant == "mp4" else ".mkv"
        write_once(folder / (stem + ext), lambda p: _write_mkv_variant(fixture, p, rev))
        if variant == "sidecar":
            write_once(
                folder / (stem + ".chs.ass"),
                lambda p: p.write_text(
                    ASS.format(first="演示追番单集字幕。", last="已自动匹配。"),
                    encoding="utf-8",
                ),
            )
        return [
            {
                "path": str(p),
                "relative": p.name,
                "release": row["title"],
                "transfer_id": row["id"],
                "size": p.stat().st_size,
                "index": i,
                "tier": row.get("tier") or "web",
            }
            for i, p in enumerate(files)
        ]

    kind, _, season_text = recipe.partition(":")
    seasons = [int(s) for s in (season_text or "1").split(",")]
    season = seasons[0]
    if collection["work"]["kind"] == "movie":
        source = "WEB-DL" if kind in ("web_archive", "web") else "BD"
        entries = [
            (
                None,
                "[Orbit] "
                + re.sub(r"[^\w .-]", "_", collection["work"]["title"])
                + f" [{source} 1080p]",
            )
        ]
    else:
        whole, tail = _numbers(collection, season)
        numbers = tail if kind == "archive" else whole
        release_name = (
            collection["work"].get("original_title") or collection["work"]["title"]
        )
        release_name = re.sub(r"[^\w .-]", "_", release_name)
        entries = [
            (n, f"[Orbit] {release_name} - S{season:02d}E{n:02d} [BD 1080p]")
            for n in numbers
        ]
        if kind in ("web_archive", "web") and len(seasons) == 1:
            entries = [
                (t["episode"], f"[WEB-DL] {release_name} - {t['key']} [1080p]")
                for t in collection["targets"]
            ]
        elif len(seasons) > 1:
            entries = [
                (target["episode"], f"[Orbit] {release_name} - {target['key']} [BD 1080p]")
                for target in collection["targets"] if target["season"] in seasons
            ]

    for number, stem in entries:
        write_once(folder / (stem + ".mkv"), lambda p: shutil.copyfile(fixture, p))
        if kind == "web_archive":
            continue
        ext = ".chs.ass"
        first, last = "星图已经展开。", "我们在下一站会合。"
        supplement_fixture = str(collection["work"].get("source_id")) in {
            "900013",
            "810013",
        }
        if number == 11 and not supplement_fixture:
            ext, first, last = (
                ".en.ass",
                "The map is open.",
                "See you at the next stop.",
            )
        elif number == 12 and not supplement_fixture:
            ext, first, last = ".zh.forced.ass", "车站", "入口"
        write_once(
            folder / (stem + ext),
            lambda p: p.write_text(
                ASS.format(first=first, last=last), encoding="utf-8"  # noqa: B023 — write_once 当场调用 producer
            ),
        )
    if kind == "full":
        write_once(folder / "NCOP01.mkv", lambda p: shutil.copyfile(fixture, p))
    return [
        {
            "path": str(p),
            "relative": p.name,
            "release": row["title"],
            "transfer_id": row["id"],
            "size": p.stat().st_size,
            "index": i,
        }
        for i, p in enumerate(files)
    ]
