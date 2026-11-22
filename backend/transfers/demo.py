"""Offline releases and tiny local media, kept separate from live download roots."""

import hashlib
import os
import re
import shutil
import uuid
from pathlib import Path
from urllib.parse import quote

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


def search(collection, source, query, page):
    work = collection["work"]
    aliases = [work["title"], work.get("original_title", ""), *work.get("aliases", [])]
    if not any(query.casefold() in str(a).casefold() for a in aliases if a):
        return [], False
    if source == "u2":
        raise TransferError(
            "CONFIG_REQUIRED", "演示环境未连接 U2；真实连接可以在设置中配置"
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
    packs = [
        ("full", "01-12", "BDRip"),
        ("web", "01-12", "WEB-DL"),
        ("raw", "01-12", "RAW"),
    ]
    if page == 1:
        packs = [("archive", "12-13", "BD Remux")]
        if (collection.get("policy") or {}).get("season_pack"):
            packs.append(("complete", "01-12", "BD Remux"))
    elif page > 1:
        return [], False
    rows = []
    for recipe, span, kind in packs:
        digest_id = hashlib.sha1(
            f"{work['title']}:{part}:{recipe}".encode()
        ).hexdigest()
        title = f"[Orbit] {work['title']} {part} [{span}] [{kind} 1080p HEVC 10bit]"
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
            "2026-04-10T10:00:00+00:00",
        )
        row["_recipe"] = recipe
        row["_season"] = season
        rows.append(row)
    return rows, page == 0


def materialize(data_dir, row, collection):
    recipe = row["recipe"]
    if not recipe:
        return []
    kind, _, season_text = recipe.partition(":")
    season = int(season_text or 1)
    fixture = Path(__file__).resolve().parents[1] / "media" / "fixtures" / "sample.mkv"
    if not fixture.is_file():
        raise TransferError("DEMO_MEDIA_MISSING", "演示媒体夹具不可读", 503)
    folder = Path(data_dir).resolve() / "downloads" / row["id"]
    folder.mkdir(parents=True, exist_ok=True)
    files = []
    if collection["work"]["kind"] == "movie":
        entries = [
            (
                None,
                "[Orbit] "
                + re.sub(r"[^\w .-]", "_", collection["work"]["title"])
                + " [BD 1080p]",
            )
        ]
    else:
        numbers = [12, 13] if kind == "archive" else list(range(1, 13))
        release_name = (
            collection["work"].get("original_title") or collection["work"]["title"]
        )
        release_name = re.sub(r"[^\w .-]", "_", release_name)
        entries = [
            (n, f"[Orbit] {release_name} - S{season:02d}E{n:02d} [BD 1080p]")
            for n in numbers
        ]

    def write_once(dest, producer):
        if not dest.exists():
            tmp = folder / (".creating-" + uuid.uuid4().hex)
            try:
                producer(tmp)
                os.replace(tmp, dest)
            finally:
                tmp.unlink(missing_ok=True)
        files.append(dest)

    for number, stem in entries:
        write_once(folder / (stem + ".mkv"), lambda p: shutil.copyfile(fixture, p))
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
                ASS.format(first=first, last=last), encoding="utf-8"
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
