"""把媒体库里已有的正片登记进入库台账（「认领」），之后和本应用自己入库的一样对待。

认领只写数据库，不碰磁盘上的任何文件：

- ``writes``：这个文件算作本应用的文件。之后 BD 入库替换旧版本时，才会连它一起换掉；
- ``published``：这一集已经入库，入库计划直接沿用这个文件，不再要下载；
- ``episode_versions``：这一集现在的版本，带片源（BD / WEB）和压制组，自动洗版靠它判断。

外挂字幕、外挂音轨等其余文件不登记，洗版替换正片时也就不会动它们。
"""

import time
from pathlib import Path

from .core import MediaError, confined, stamp, token
from .ledger import new_version_id, record_installed_version
from .publish import _path_key, library_root
from .subtitles import database


def _owned(db, path):
    row = db.execute(
        "SELECT phase FROM writes WHERE dest=?", (_path_key(path),)
    ).fetchone()
    return bool(row and row["phase"] == "done")


def adopt(data_dir, config, collection, entries, *, now=None):
    """登记 ``entries`` 里的文件为这张片单已入库的集；返回 ``{集: 版本 ID}``。

    ``entries``：``[{"key", "path", "tier", "release_group", "parts"}]``，``parts`` 是分段电影
    其余几段，和第一段算同一个版本。任何一个文件不在片单的
    媒体库目录里、不是普通文件，或者这一集已经有入库记录，整批都不登记。
    """
    cid = str(collection["id"])
    root = library_root(config, collection)
    stamp_now = float(time.time() if now is None else now)
    checked = []
    for entry in entries:
        path = Path(entry["path"])
        for file in (path, *map(Path, entry.get("parts") or ())):
            if file.is_symlink() or not file.is_file():
                raise MediaError("ADOPT_MISSING", f"文件不存在或不是普通文件：{file.name}")
            try:
                confined(file, [root])
            except MediaError:
                raise MediaError(
                    "ADOPT_OUTSIDE", f"文件不在片单的媒体库目录里：{file.name}"
                ) from None
        checked.append((str(entry["key"]), path, entry))
    versions = {}
    with database(data_dir) as db:
        db.execute("BEGIN IMMEDIATE")
        taken = {
            r["target"]
            for r in db.execute(
                "SELECT target FROM published WHERE collection=?", (cid,)
            )
        } | {
            r["target"]
            for r in db.execute(
                "SELECT target FROM episode_versions WHERE collection=? AND state='installed'",
                (cid,),
            )
        }
        if taken.intersection(key for key, _, _ in checked):
            raise MediaError("ADOPT_TAKEN", "这张片单已经有入库记录")
        for key, path, entry in checked:
            signature = token(stamp(path))
            parts = [Path(p) for p in entry.get("parts") or ()]
            for file in (path, *parts):
                if not _owned(db, file):
                    # 没有入库回执的文件才补一条；本应用自己写入的文件保留原有回执。
                    db.execute(
                        "INSERT OR REPLACE INTO writes(dest,source,identity,phase) VALUES(?,?,?,'done')",
                        (_path_key(file), str(file), token(stamp(file))),
                    )
            db.execute(
                "INSERT INTO published(collection,target,source,dest) VALUES(?,?,?,?)",
                (cid, key, str(path), str(path)),
            )
            version_id = new_version_id()
            record_installed_version(
                db,
                cid,
                key,
                source=str(path),
                dest=str(path),
                tier=entry.get("tier") or "unknown",
                release_group=entry.get("release_group") or "",
                source_stamp=signature,
                sidecars=[str(p) for p in parts],
                version_id=version_id,
                now=stamp_now,
            )
            versions[key] = version_id
    return versions
