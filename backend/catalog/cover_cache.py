"""Use bundled public thumbnails when a matching Bangumi subject is available."""

from functools import lru_cache
from pathlib import Path


@lru_cache(maxsize=1)
def _bundled_ids():
    frontend = Path(__file__).resolve().parents[2] / "frontend"
    assets = frontend / "dist"
    if not assets.is_dir():
        assets = frontend / "public"
    return {p.stem for p in (assets / "art" / "bangumi").glob("*.jpg")}


def wall_poster(card):
    url = card.get("poster")
    ident = str(card["subject_id"])
    if url and url.startswith("https://") and ident in _bundled_ids():
        return f"/art/bangumi/{ident}.jpg"
    return url
