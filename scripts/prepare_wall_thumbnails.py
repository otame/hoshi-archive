"""Cache the first Japanese TV posters per season and a rotating login selection."""

import argparse
import io
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path

import httpx
from PIL import Image, ImageOps

from backend.catalog import archive


def pick():
    today = date.today()
    groups = []
    for year in range(today.year + 1, 1899, -1):
        record = archive.year(year)
        rows = [
            c
            for c in (record or {}).get("rows", [])
            if c["type"] == "TV" and "JP" in c["regions"] and c.get("poster")
        ]
        rows.sort(key=lambda c: (c["date"], -c["subject_id"]), reverse=True)
        if year == today.year:
            popular = sorted(
                (c for c in rows if c["date"] <= today.isoformat()),
                key=lambda c: c["votes"],
                reverse=True,
            )
            groups.extend(popular[:10])
        for quarter in range(4, 0, -1):
            group = [c for c in rows if (int(c["date"][5:7]) - 1) // 3 + 1 == quarter]
            groups.extend(group[: 2 if year >= today.year - 10 else 1])
    return {c["subject_id"]: c["poster"] for c in groups}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--proxy")
    parser.add_argument(
        "--cards",
        type=Path,
        help="Optional live-year JSON with official CDN image URLs",
    )
    args = parser.parse_args()
    posters = pick()
    if args.cards:
        for c in json.loads(args.cards.read_text(encoding="utf-8-sig"))["cards"]:
            if c["subject_id"] in posters and (c.get("poster") or "").startswith(
                "https://lain.bgm.tv/"
            ):
                posters[c["subject_id"]] = c["poster"]
    folder = Path(__file__).resolve().parents[1] / "frontend/public/art/bangumi"
    folder.mkdir(parents=True, exist_ok=True)
    headers = {"User-Agent": "HoshiArchive/1.0 (self-hosted seasonal poster catalog)"}
    with httpx.Client(
        proxy=args.proxy, headers=headers, follow_redirects=True, timeout=10
    ) as client:

        def save(item):
            ident, url = item
            dest = folder / f"{ident}.jpg"
            if dest.is_file():
                return 1
            try:
                with client.stream("GET", url) as r:
                    if r.status_code != 200 or r.url.host not in {
                        "lain.bgm.tv",
                        "lain.bangumi.tv",
                    }:
                        return 0
                    data = bytearray()
                    for block in r.iter_bytes():
                        data.extend(block)
                        if len(data) > 3_000_000:
                            return 0
                with Image.open(io.BytesIO(data)) as img:
                    if min(img.size) < 32:
                        return 0
                    img = ImageOps.exif_transpose(img).convert("RGB")
                    img.thumbnail((420, 640))
                    temp = dest.with_suffix(".part")
                    img.save(temp, "JPEG", quality=78, optimize=True)
                    temp.replace(dest)
                return 1
            except (httpx.HTTPError, OSError, ValueError):
                return 0

        with ThreadPoolExecutor(max_workers=5) as pool:
            count = sum(pool.map(save, posters.items()))
    print(f"Local thumbnails available for {count}/{len(posters)} selected subjects.")


if __name__ == "__main__":
    main()
