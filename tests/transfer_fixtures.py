"""把已有下载夹具中的片单写入临时片单库，手工推进同一套调度。"""

from contextlib import nullcontext
from unittest.mock import patch

from backend.library import Library
from backend.storage import dump
from backend.transfers import service


def advance_downloads(root, config, collection, *, qb=None):
    lib = Library(root, config["mode"])
    cid = collection["id"]
    cfg = {"download_root": str(root / "downloads"), **config}
    lib.config = lambda: cfg
    try:
        with lib.store.tx() as run:
            run("""INSERT OR IGNORE INTO collections(
                    id,identity,work,ordering,targets,policy,library_root,link_source,
                    created,updated,decisions,cancelled)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                (cid, cid, dump(collection.get("work") or {}), "aired",
                 dump(collection.get("targets") or []), dump(collection.get("policy") or {}),
                 str(root / "library"), dump(collection.get("link_source")),
                 lib.utcnow(), lib.utcnow(), dump(collection.get("decisions") or {}),
                 int(bool(collection.get("cancelled")))))
        with patch.object(service, "QBittorrent", return_value=qb) if qb else nullcontext():
            if not collection.get("cancelled"):
                lib.downloads.step()
        current = {**lib.collection(cid), **collection}
        return service.load_assets(root, cfg, current)
    finally:
        lib.close()
