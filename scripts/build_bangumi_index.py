"""Build the bundled anime index from bangumi/Archive's weekly subject.jsonlines."""

import argparse
import gzip
import json
import os
import re
import sqlite3
import tempfile
from collections import defaultdict
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from zipfile import ZipFile

from backend.catalog import archive
from backend.catalog.common import compact
from backend.catalog.discovery import to_card


def _wiki_fields(wiki):
    """Only fields used by to_card or the collection flow are needed from the raw wiki."""
    fields = []
    for match in re.finditer(
        r"(?m)^\s*\|([^=\n|]+)=([^\n]*)(?:\n((?:(?:\s*\[[^\n]*\]|\s*)\n?)+))?", wiki
    ):
        name, value, lines = match.groups()
        stripped = value.strip()
        if stripped == "{":
            entries = [
                dict(v=v.split("|")[-1].strip())
                for v in re.findall(r"\[(.*?)\]", lines or "")
                if v.split("|")[-1].strip()
            ]
            value = entries
        else:
            value = stripped
        fields.append({"key": name.strip(), "value": value})
    return fields


def archive_card(row):
    if (
        row.get("type") != 2
        or row.get("nsfw")
        or not re.fullmatch(r"\d{4}-\d\d-\d\d", row.get("date") or "")
    ):
        return None
    if row.get("platform") not in (1, 2, 3, 5):
        return None
    fields = _wiki_fields(row.get("infobox") or "")
    episodes = next(
        (
            f["value"]
            for f in fields
            if f["key"] in {"话数", "話数", "集数", "集數"}
            and isinstance(f["value"], str)
            and f["value"].isdigit()
        ),
        None,
    )
    return to_card(
        {
            **row,
            "infobox": fields,
            "eps": int(episodes) if episodes else None,
            "rating": {
                "score": row.get("score"),
                "total": sum((row.get("score_details") or {}).values()),
            },
            "images": {
                "common": f"https://api.bgm.tv/v0/subjects/{int(row['id'])}/image?type=common"
            },
        }
    )


def build(source: Path, output: Path, updated: datetime):
    by_year = defaultdict(list)
    with ZipFile(source) as z, z.open("subject.jsonlines") as subjects:
        for line in subjects:
            card = archive_card(json.loads(line))
            if card:
                by_year[int(card["date"][:4])].append(card)
    if not by_year:
        raise ValueError("Bangumi 归档中没有有效的动画条目")
    # A year with zero matching records is itself a known result in a complete dump.
    for y in range(min(1900, min(by_year)), max(updated.year + 1, max(by_year)) + 1):
        by_year.setdefault(y, [])
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        dir=output.parent, suffix=".tmp", delete=False
    ) as tmp:
        dest = Path(tmp.name)
    try:
        with closing(sqlite3.connect(dest)) as db, db:
            db.executescript("""
                CREATE TABLE years(year INTEGER PRIMARY KEY, updated REAL NOT NULL, cards BLOB NOT NULL);
                CREATE TABLE subjects(id INTEGER PRIMARY KEY, year INTEGER NOT NULL);""")
            for y, cards in sorted(by_year.items()):
                data = gzip.compress(compact(cards).encode(), compresslevel=7, mtime=0)
                db.execute(
                    "INSERT INTO years VALUES(?,?,?)", (y, updated.timestamp(), data)
                )
                db.executemany(
                    "INSERT INTO subjects VALUES(?,?)",
                    ((c["subject_id"], y) for c in cards),
                )
        os.replace(dest, output)
    finally:
        dest.unlink(missing_ok=True)
    return len(by_year), sum(map(len, by_year.values()))


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("source", type=Path)
    p.add_argument(
        "--updated", required=True, help="官方导出发布时间，ISO 8601，含时区"
    )
    p.add_argument("--output", type=Path, default=archive.PATH)
    args = p.parse_args()
    published = datetime.fromisoformat(args.updated.replace("Z", "+00:00"))
    if published.tzinfo is None:
        p.error("--updated 必须包含时区")
    years, subjects = build(
        args.source, args.output, published.astimezone(timezone.utc)
    )
    print(f"{args.output} · {years} years / {subjects} subjects")
