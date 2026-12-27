"""已认领的库存改集号时，片单登记、入库台账和用户的选择跟着文件一起改。

文件由 ``inventory_reorg`` 移动；这里先只读核对能不能改（``problems``），再在文件移动之后、
同一次操作之内改写记录（``rewrite``）。改写失败时由调用方把文件放回原处。

跟着视频走的：版本、片源、硬字幕确认、不再补字幕、内封字幕的选择。
跟着字幕走的：外挂字幕的选择和它的语言。
"""

import copy
import json
import time
from dataclasses import dataclass, field
from pathlib import Path

from ..storage import dump
from ..transfers.store import db as transfer_db
from .core import MediaError, stamp, token
from .decisions import (
    chosen_subtitle_id,
    hardsub_file,
    is_waived,
    old_subtitles,
    record_hardsub,
    record_subtitle,
    record_subtitle_swap,
    record_waive,
)
from .layout_migration import _relocate_proofs
from .ledger import is_legacy_version_id, legacy_version_id, new_version_id
from .publish import _path_key
from .relocation import _check_idle, _verify_registered
from .subtitles import database, pool


@dataclass
class Move:
    """一个文件：从哪里到哪里，从哪一集到哪一集（两者都可能不变）。"""

    old: Path
    new: Path
    from_key: str
    to_key: str
    video: bool
    before: list = field(default_factory=list)

    def reversed(self):
        return Move(self.new, self.old, self.to_key, self.from_key, self.video)


def owner(data_dir, videos):
    """这些视频登记在哪张片单里：片单编号；都没登记时为 None。"""
    keys = {_path_key(Path(v)) for v in videos}
    with database(data_dir) as db:
        found = {
            str(row["collection"])
            for row in db.execute("SELECT collection,dest FROM published")
            if row["dest"] and _path_key(Path(row["dest"])) in keys
        }
    if len(found) > 1:
        raise MediaError("PAIRING_SHARED", "这几个视频分别登记在几张片单里，不能一起改")
    return next(iter(found), None)


def problems(library, cid, moves):
    """现在不能改的原因；为空时可以改。只读。"""
    collection = library.collection(cid)
    if collection["cancelled"] or collection.get("state") != "active":
        return ["这张片单已停用，请先恢复"]
    found = []
    videos = [m for m in moves if m.video]
    targets = {t["key"] for t in collection["targets"]}
    outside = sorted({m.to_key for m in videos if m.to_key != m.from_key} - targets)
    if outside:
        found.append(f"{'、'.join(outside)} 不在这张片单里")
    mode = library.config().get("mode")
    with transfer_db(library.folder, mode) as db:
        waiting = db.execute(
            "SELECT 1 FROM links l JOIN transfers t ON t.id=l.transfer_id "
            "WHERE l.collection=? AND t.status<>'retired' LIMIT 1",
            (cid,),
        ).fetchone()
    if waiting:
        # 下载源还在时，整理会按下载文件原来的集号重新入库，改了也会被改回去。
        found.append("这张片单还有没清理的下载任务，请在片单里用「调整文件集号」，或等清理完再改")
    with database(library.folder) as db:
        held = {
            row["target"]: row["dest"]
            for row in db.execute("SELECT target,dest FROM published WHERE collection=?", (cid,))
        }
        moving = {_path_key(m.old) for m in videos}
        for m in videos:
            dest = held.get(m.from_key)
            if not dest or _path_key(Path(dest)) != _path_key(m.old):
                found.append(f"{m.old.name} 在片单里登记的不是 {m.from_key}，请先刷新片单核对")
            taken = held.get(m.to_key)
            if m.to_key != m.from_key and taken and _path_key(Path(taken)) not in moving:
                found.append(f"{m.to_key} 在片单里已经是另一个文件：{Path(taken).name}")
        changed = [m for m in moves if _path_key(m.old) != _path_key(m.new)]
        try:
            for folder in {m.old.parent for m in changed}:
                _check_idle(db, cid, folder)
            for m in changed:
                row = db.execute(
                    "SELECT dest,source,identity,phase FROM writes WHERE dest=?", (_path_key(m.old),)
                ).fetchone()
                if row:
                    _verify_registered(m.old, row)
        except MediaError as exc:
            found.append(exc.message)
        if db.execute(
            "SELECT 1 FROM staging_wants WHERE collection=? AND done=0 LIMIT 1", (cid,)
        ).fetchone():
            found.append("还有文件正在准备入库，请稍后再试")
    return found


def _sidecar(path):
    """库内外挂字幕的候选编号，和 ``source_files.nearby_subtitles`` 一致。"""
    return "sidecar:" + token(str(Path(path).resolve()))[:20]


def _move_rows(db, table, moved, change):
    """把主键是文件路径的几行一起换到新路径。先全部取出再写回，互换时不会撞上对方。"""
    rows = []
    for old_key in moved:
        rows += [(old_key, dict(r)) for r in db.execute(f"SELECT * FROM {table} WHERE dest=?", (old_key,))]
    for key in {*moved, *(_path_key(m.new) for m in moved.values())}:
        db.execute(f"DELETE FROM {table} WHERE dest=?", (key,))
    for old_key, row in rows:
        m = moved[old_key]
        row = {**row, "dest": _path_key(m.new), **change(row, m)}
        names = ",".join(row)
        db.execute(
            f"INSERT INTO {table}({names}) VALUES({','.join('?' * len(row))})", tuple(row.values())
        )


def rewrite(library, db, cid, moves):
    """文件已经在新位置上，在 ``db`` 这次事务里改写台账，并保存片单里的选择。"""
    moved = {_path_key(m.old): m for m in moves if _path_key(m.old) != _path_key(m.new)}
    videos = [m for m in moves if m.video]
    paths = {key: str(m.new) for key, m in moved.items()}
    after = {key: token(stamp(m.new)) for key, m in moved.items()}

    def renamed(path):
        return paths.get(_path_key(Path(path)), path) if path else path

    # 字幕包来的选择记的是字幕包里的编号；它写成了哪份库内字幕，要在路径改掉之前查。
    written = {
        row["source"]: m
        for key, m in ((_path_key(m.old), m) for m in moves if not m.video)
        for row in db.execute("SELECT source FROM writes WHERE dest=?", (key,))
    }
    subtitles = {_sidecar(m.old): m for m in moves if not m.video}
    subtitles |= {
        item["id"]: written[item["path"]]
        for item in pool(library.folder, {"id": cid}) if item.get("path") in written
    }

    elsewhere = [
        (row["dest"], str(m.new))
        for key, m in moved.items()
        for row in db.execute("SELECT dest FROM writes WHERE source=?", (str(m.old),))
        if row["dest"] not in moved
    ]
    _move_rows(db, "writes", moved, lambda row, m: {
        "source": renamed(row["source"]), "identity": after[_path_key(m.old)],
    })
    for dest, source in elsewhere:
        db.execute("UPDATE writes SET source=? WHERE dest=?", (source, dest))
    _move_rows(db, "verified", moved, lambda row, m: {
        "source": renamed(row["source"]), "identity": after[_path_key(m.old)],
    })
    _move_rows(db, "episode_mux", moved, lambda row, m: {
        "output": after[_path_key(m.old)] if row["output"] == token(m.before) else row["output"],
    })

    published = {
        row["target"]: dict(row)
        for row in db.execute("SELECT * FROM published WHERE collection=?", (cid,))
    }
    for m in videos:
        db.execute("DELETE FROM published WHERE collection=? AND target=?", (cid, m.from_key))
    for m in videos:
        db.execute(
            "INSERT INTO published(collection,target,source,dest) VALUES(?,?,?,?)",
            (cid, m.to_key, renamed(published[m.from_key]["source"]), str(m.new)),
        )

    versions, now = {}, float(time.time())
    installed = {
        row["target"]: dict(row)
        for row in db.execute(
            "SELECT * FROM episode_versions WHERE collection=? AND state='installed'", (cid,)
        )
    }
    ids = {m.from_key: (installed.get(m.from_key) or {}).get("id") for m in videos}
    for m in videos:
        if ids[m.from_key]:
            # 每一集只能有一个 installed，互换时先都让开。
            db.execute("UPDATE episode_versions SET state='moving' WHERE id=?", (ids[m.from_key],))
    for m in videos:
        row = installed.get(m.from_key)
        if row is None:
            versions[m.from_key] = (legacy_version_id(cid, m.from_key), legacy_version_id(cid, m.to_key))
            continue
        # 旧版登记的编号里写着集号，换了集就换成不带集号的。
        fresh = m.from_key != m.to_key and is_legacy_version_id(row["id"])
        version = new_version_id() if fresh else row["id"]
        sidecars = [renamed(p) for p in json.loads(row["sidecars"] or "[]")]
        db.execute(
            "UPDATE episode_versions SET id=?,target=?,source=?,dest=?,sidecars=?,state='installed',updated=? "
            "WHERE id=?",
            (version, m.to_key, renamed(row["source"]), str(m.new),
             json.dumps(sidecars, ensure_ascii=False, separators=(",", ":")), now, row["id"]),
        )
        versions[m.from_key] = (row["id"], version)
    _relocate_proofs(db, {str(m.old): str(m.new) for m in moved.values()})
    _rekey_proofs(db, cid, videos)

    collection = library.collection(cid)
    decisions = _follow(collection, videos, versions, subtitles, renamed)
    stamp_now = library.utcnow()
    changes = "、".join(f"{m.from_key}→{m.to_key}" for m in videos if m.from_key != m.to_key)
    revision = library.store.one("SELECT media_revision FROM collections WHERE id=?", (cid,))
    # The library and media ledger are separate SQLite databases. Keep the
    # follow-up in the same transaction as the new paths and the undo record.
    return {
        "cid": cid, "revision": revision["media_revision"], "decisions": decisions,
        "now": stamp_now,
        "message": f"已改名 {len(moved)} 个库存文件" + (f"（视频 {changes}）" if changes else "（只调整字幕）"),
    }


def apply_decisions(library, follow):
    """Apply a committed pairing once, preserving any intervening user edits."""
    cid = follow["cid"]
    with library.store.tx() as run:
        current = run(
            "SELECT decisions,media_revision FROM collections WHERE id=?", (cid,)
        ).first()
        if not current:
            raise MediaError("REORG_CONFLICT", "片单已不存在，无法恢复库存重排后的选择")
        if current[1] != follow["revision"]:
            if json.loads(current[0]) == follow["decisions"]:
                return
            raise MediaError("REORG_CONFLICT", "片单在重排期间有变化，已保留当前选择，请核对")
        run(
            "UPDATE collections SET decisions=?,media_revision=media_revision+1,next_run=0,updated=? "
            "WHERE id=?",
            (dump(follow["decisions"]), follow["now"], cid),
        )
        library.log(run, cid, "inventory_paired", follow["message"], now=follow["now"])


def _rekey_proofs(db, cid, videos):
    """清理下载源时留下的入库凭据里也记着集号。"""
    for row in db.execute(
        "SELECT id,result FROM requests WHERE collection=? AND id LIKE 'source-proof:%'", (cid,)
    ).fetchall():
        try:
            proof = json.loads(row["result"])
        except ValueError:
            continue
        if not isinstance(proof, dict) or not isinstance(proof.get("keys"), list):
            continue
        # 路径已经换成新的，所以按新路径认。
        outputs = proof.get("outputs") or {}
        renumbered = {m.from_key: m.to_key for m in videos if str(m.new) in outputs}
        keys = [renumbered.get(k, k) for k in proof["keys"]]
        if keys != proof["keys"]:
            db.execute(
                "UPDATE requests SET result=? WHERE collection=? AND id=?",
                (json.dumps({**proof, "keys": keys}, ensure_ascii=False), cid, row["id"]),
            )


def _follow(collection, videos, versions, subtitles, renamed):
    """改过集号以后的 decisions。"""
    old = collection["decisions"]
    d = copy.deepcopy(old)
    rows = {r.get("key"): r for r in collection["report"].get("rows") or ()}
    at = {m.to_key: versions[m.from_key][1] for m in videos}

    for m in videos:
        version = versions[m.from_key][0]
        for name in ("subtitles_v2", "hardsubs_v2", "hardsub_files"):
            entry = (d.get(name) or {}).get(m.from_key)
            if isinstance(entry, dict):
                entry.pop(version, None)
        waived = (d.get("waivers_v2") or {}).get(m.from_key)
        if isinstance(waived, list) and version in waived:
            waived.remove(version)
        if is_legacy_version_id(version):
            for name in ("subtitles", "hardsubs"):
                if isinstance(d.get(name), dict):
                    d[name].pop(m.from_key, None)
            if isinstance(d.get("waivers"), list):
                d["waivers"] = [k for k in d["waivers"] if k != m.from_key]
        if isinstance(d.get("subtitle_swaps"), dict):
            d["subtitle_swaps"].pop(m.from_key, None)

    languages = dict(old.get("subtitle_languages") or {})
    spoken = {k: v for k, v in languages.items() if k not in subtitles or not k.startswith("sidecar:")}
    spoken |= {_sidecar(m.new): languages[k] for k, m in subtitles.items() if k in languages}
    if spoken or languages:
        d["subtitle_languages"] = spoken

    for m in videos:
        version, fresh = versions[m.from_key]
        if is_waived(old, m.from_key, version_id=version):
            record_waive(d, m.to_key, version_id=fresh)
        scoped = ((old.get("hardsubs_v2") or {}).get(m.from_key) or {}).get(version)
        burned = scoped or (
            is_legacy_version_id(version) and (old.get("hardsubs") or {}).get(m.from_key)
        )
        if burned:
            file = hardsub_file(old, m.from_key, version_id=version)
            if not file and burned == (rows.get(m.from_key) or {}).get("source_identity"):
                # 确认的就是库里这个文件：路径变了，凭文件本身的标识沿用。
                file = token(stamp(m.new))
            record_hardsub(d, m.to_key, burned, version_id=fresh, file=file)
        chosen = chosen_subtitle_id(old, m.from_key, version_id=version)
        if not chosen:
            continue
        if side := subtitles.get(chosen):
            key, candidate = side.to_key, _sidecar(side.new)
        elif str(chosen).startswith("track:"):
            key, candidate = m.to_key, chosen
        else:
            # 还没写进库的字幕是按集号选的，留在原来的集号上。
            key, candidate = m.from_key, chosen
        if key in at:
            record_subtitle(d, key, candidate, version_id=at[key])
            if swap := old_subtitles(old, m.from_key, chosen):
                record_subtitle_swap(d, key, candidate, keep=swap == "keep")
    if isinstance(d.get("subtitle_targets"), dict):
        d["subtitle_targets"] = {renamed(p): v for p, v in d["subtitle_targets"].items()}
    return d
