"""A download that holds two movies: give the second one to its own collection."""

from pathlib import PurePosixPath

from fastapi import HTTPException

from .media.core import film_matches
from .release_titles import film_query
from .schemas.errors import inactive
from .selection import resolve
from .storage import dump, json_dict
from .transfers import service
from .transfers.torrents import TransferError


def _waiting(c):
    """可以收进别的电影片单的文件：认出来的另一部电影；自己的正片还没找到时，
    也包括没对上的文件，它可能根本不是这部电影。"""
    videos = c["report"].get("videos") or []
    found = c["work"].get("kind") != "movie" or any(v["keys"] for v in videos)
    return {
        v["asset_id"]: v
        for v in videos
        if v.get("mapping") == "film"
        or not (found or v["keys"] or v.get("extra") or v.get("mapping"))
    }


def _identity(work):
    return work.get("provider"), work.get("kind"), str(work.get("source_id"))


def options(library, cid):
    """The other films of this collection's downloads, with the collections they fit."""
    c = library.collection(cid)
    films = _waiting(c)
    known = []
    if films:
        for row in library.store.all(
            "SELECT id,work FROM collections WHERE id<>? AND cancelled=0 AND state='active' ORDER BY created",
            (cid,),
        ):
            work = json_dict(row["work"])
            if work.get("kind") == "movie" and _identity(work) != _identity(c["work"]):
                known.append((row["id"], work))
    return {
        "items": [
            {
                "asset_id": ident,
                "relative": film["relative"],
                "query": film_query(PurePosixPath(film["relative"].replace("\\", "/")).stem),
                "collections": [
                    {
                        "id": other,
                        "title": work["title"],
                        "year": work.get("year"),
                        "provider": work["provider"],
                        "source_id": str(work["source_id"]),
                    }
                    for other, work in known
                    if film_matches(work, film["relative"])
                ],
            }
            for ident, film in films.items()
        ]
    }


def share(library, cid, body):
    ident = body.get("asset_id")
    ref = body.get("work_ref")
    if not isinstance(ident, str) or not isinstance(ref, dict) or ref.get("kind") != "movie":
        raise HTTPException(422, "请选择文件和它对应的电影")
    c = library.collection(cid)
    if ident not in _waiting(c):
        raise HTTPException(409, "下载文件已变化，请刷新后重新选择")
    if _identity(ref) == _identity(c["work"]):
        raise HTTPException(422, "这就是当前片单的电影；要换正片请在「修正文件与目标集的对应」里指定")
    # Reads the catalogue, so it stays outside the worker's locks.
    wanted = resolve(
        library, {"work_ref": ref, "keys": ["movie"], "policy": _policy(c)}, archive=True
    )
    with library.working(), library.guard:
        c = library.collection(cid)
        if c["cancelled"] or c["state"] != "active":
            raise inactive()
        if ident not in _waiting(c):
            raise HTTPException(409, "下载文件已变化，请刷新后重新选择")
        other = library.find_by_owner(
            wanted["work"], wanted["order"], wanted["targets"]
        ) or library.create(**wanted)
        if other["cancelled"] or other["state"] != "active":
            raise HTTPException(409, "那部电影的片单已暂停或停止跟踪，请先恢复它")
        try:
            service.share(
                library.folder, library.config()["mode"], cid, ident.partition(":")[0], other["id"]
            )
        except TransferError as exc:
            raise HTTPException(exc.status, exc.message) from None
        decisions = other["decisions"]
        decisions.setdefault("mappings", {})[ident] = ["movie"]
        stamp = library.utcnow()
        with library.store.tx() as run:
            run(
                "UPDATE collections SET decisions=?,next_run=0,updated=? WHERE id=?",
                (dump(decisions), stamp, other["id"]),
            )
            if _waiting(c)[ident].get("mapping") != "film":
                # 这边没认出来的文件，收走以后就不再问是不是这部电影。
                own = c["decisions"]
                own.setdefault("mappings", {})[ident] = []
                run("UPDATE collections SET decisions=? WHERE id=?", (dump(own), cid))
            run("UPDATE collections SET next_run=0,media_revision=media_revision+1 WHERE id=?", (cid,))
            library.log(run, other["id"], "map", c["work"]["title"] + " 的下载", now=stamp)
            library.log(run, cid, "map", "收进《" + other["work"]["title"] + "》", now=stamp)
    library.changed.set()
    library.invalidate_reviews(other["id"])
    return {"id": other["id"], "title": other["work"]["title"]}


def _policy(c):
    return {key: value for key, value in c["policy"].items() if key != "season_pack" and isinstance(value, bool)}
