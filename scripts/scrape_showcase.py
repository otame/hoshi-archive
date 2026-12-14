"""Scrape Studio TRIGGER's filmography from TMDB into the demo catalogue.

The demo shows real works, scraped with the same code the live app uses, and keeps only
their records and image addresses: pictures are loaded from TMDB's image CDN when viewed.

    TMDB_TOKEN=<v3 key or v4 token> python -m scripts.scrape_showcase

The token may also sit in a git-ignored ``.env`` at the project root. Where
api.themoviedb.org cannot be reached, set ``TMDB_API_BASE=https://api.tmdb.org/3``.
"""

import json
import os
import sys
from datetime import date
from pathlib import Path

from backend.catalog import artwork, metadata
from backend.catalog.common import CatalogError

ROOT = Path(__file__).resolve().parent.parent
TARGET = ROOT / "backend" / "catalog" / "showcase.json"
STUDIO = "TRIGGER"
# Streaming-only premieres are filed as WEB on the poster wall, like Bangumi does.
_STREAMERS = {"netflix", "disney+", "amazon prime video", "prime video", "crunchyroll", "hulu"}
_BASES = ("https://api.themoviedb.org/3", "https://api.tmdb.org/3")
_LOGOS, _BACKDROPS, _POSTERS = 4, 8, 2


def _token():
    value = os.environ.get("TMDB_TOKEN", "").strip()
    env = ROOT / ".env"
    if not value and env.exists():
        for line in env.read_text("utf-8").splitlines():
            name, _, rest = line.partition("=")
            if name.strip() == "TMDB_TOKEN":
                value = rest.strip().strip("'\"")
    if not value:
        sys.exit("缺少 TMDB_TOKEN：请设为环境变量，或写进项目根目录的 .env")
    return value


def _connect(config):
    """Pick the first TMDB host that answers from this network."""
    wanted = os.environ.get("TMDB_API_BASE", "").strip().rstrip("/")
    for base in [wanted] if wanted else _BASES:
        metadata._tmdb = base
        try:
            metadata.tmdb(config, "/configuration")
            return base
        except CatalogError as exc:
            if exc.status in (401, 403, 422):
                sys.exit(f"TMDB 拒绝了这个密钥（{exc.status}）")
            print(f"  {base} 不可用：{exc}", file=sys.stderr)
    sys.exit("连不上 TMDB：请配置代理，或设置 TMDB_API_BASE")


def _studios(config):
    found = metadata.tmdb(config, "/search/company", query=STUDIO).get("results") or []
    rows = [
        row
        for row in found
        if (row.get("name") or "").strip().lower() == STUDIO.lower()
        and row.get("origin_country") == "JP"
    ]
    if not rows:
        sys.exit("TMDB 上没有找到 TRIGGER 的公司条目")
    return rows


def _discover(config, kind, studios):
    page, out = 1, {}
    while True:
        response = metadata.tmdb(
            config,
            f"/discover/{kind}",
            with_companies="|".join(str(row["id"]) for row in studios),
            include_adult="false",
            sort_by="popularity.desc",
            page=page,
        )
        for row in response.get("results") or []:
            out[int(row["id"])] = row
        if page >= min(int(response.get("total_pages") or 1), 20):
            return out
        page += 1


def _logos(images):
    """The best few in each language, so every title-language preference has a choice."""
    kept = []
    for language in (*artwork.LANGUAGES, ""):
        ranked = artwork._ranked_logos(
            [item for item in images if item["language"] == language], language
        )
        kept.extend(ranked[:_LOGOS])
    return kept


def _posters(images):
    """The best couple in each language, so every poster-language preference has one."""
    kept = []
    for language in artwork.LANGUAGES:
        mine = [item for item in images if item["language"] == language]
        best = artwork.pick_poster(mine, language)
        mine.sort(key=lambda item: item["url"] != best)
        kept.extend(mine[:_POSTERS])
    return kept


def _record(config, kind, source_id):
    raw = metadata.tmdb(config, f"/{kind}/{source_id}")
    work = metadata.get_work(config, "tmdb", kind, source_id)
    episodes = metadata.get_episodes(config, "tmdb", kind, source_id)
    art = artwork._fetch(config, "tmdb", kind, source_id)
    networks = {(row.get("name") or "").lower() for row in raw.get("networks") or []}
    if kind == "movie":
        form = "Movie" if (raw.get("runtime") or 0) >= 45 else "OVA"
    else:
        form = "WEB" if networks and networks <= _STREAMERS else "TV"
    seasons = [
        dict(
            season=int(row["season_number"]),
            name=row.get("name") or "",
            date=row.get("air_date") or "",
            episode_count=int(row.get("episode_count") or 0),
            poster=f"https://image.tmdb.org/t/p/w500{row['poster_path']}"
            if row.get("poster_path")
            else None,
        )
        for row in raw.get("seasons") or []
        if int(row.get("season_number") or 0) > 0
    ]
    return dict(
        work=work,
        form=form,
        score=round(float(raw.get("vote_average") or 0), 1) or None,
        votes=int(raw.get("vote_count") or 0),
        popularity=round(float(raw.get("popularity") or 0), 2),
        runtime=raw.get("runtime"),
        seasons=seasons,
        episodes=episodes,
        logos=_logos(art["logos"]),
        backdrops=artwork._ranked_backdrops(art["backdrops"])[:_BACKDROPS],
        posters=_posters(art["posters"]),
    )


def main():
    config = dict(mode="live", tmdb_token=_token(), probe_timeout=25)
    base = _connect(config)
    studios = _studios(config)
    print(f"TMDB：{base}；公司条目 {[row['id'] for row in studios]}")
    records = []
    for kind in ("tv", "movie"):
        listed = _discover(config, kind, studios)
        print(f"{kind}: {len(listed)} 部")
        for source_id in sorted(listed):
            try:
                record = _record(config, kind, source_id)
            except CatalogError as exc:
                print(f"  跳过 {kind}/{source_id}：{exc}", file=sys.stderr)
                continue
            work = record["work"]
            if not work.get("poster") or not work.get("date"):
                print(f"  跳过 {kind}/{source_id} {work.get('title')}：没有海报或日期")
                continue
            records.append(record)
            print(
                f"  {kind}/{source_id} {work['title']}（{work['date'][:4]}）"
                f" logo {len(record['logos'])} 横幅 {len(record['backdrops'])}"
                f" 集 {len(record['episodes'])}"
            )
    records.sort(key=lambda r: (r["work"]["date"], r["work"]["kind"], r["work"]["source_id"]))
    snapshot = dict(
        source="TMDB",
        studio=STUDIO,
        companies=[int(row["id"]) for row in studios],
        scraped=date.today().isoformat(),
        works=records,
    )
    TARGET.write_text(
        json.dumps(snapshot, ensure_ascii=False, indent=1, sort_keys=True) + "\n", "utf-8"
    )
    print(f"写入 {TARGET.relative_to(ROOT)}：{len(records)} 部作品")


if __name__ == "__main__":
    main()
