"""用户对片单里某一集、某个文件的决定：放行、确认硬字幕、选字幕、指定或重排集号，
以及目标冲突时留哪个文件。"""

import json
from pathlib import Path

from fastapi import HTTPException

from .. import uncounted
from ..schemas.errors import inactive
from ..storage import dump


def _assigns_each_file(data):
    """resequence 的第一种写法：逐个文件写明它是哪几集（空列表表示花絮）。"""
    from ..media.decisions import MAX_SEQUENCE

    return (
        isinstance(data.get("mappings"), dict)
        and 0 < len(data["mappings"]) <= MAX_SEQUENCE
        and all(
            isinstance(ks, list) and all(isinstance(k, str) for k in ks)
            for ks in data["mappings"].values()
        )
    )


def _assigns_a_run(data):
    """resequence 的第二种写法：一串文件从某一集起顺次往后排，不给起点就是撤销指定。"""
    from ..media.decisions import MAX_SEQUENCE

    return (
        isinstance(data.get("files"), list)
        and 0 < len(data["files"]) <= MAX_SEQUENCE
        and all(isinstance(f, str) and f for f in data["files"])
        and len(set(data["files"])) == len(data["files"])
        and (data.get("start") is None or isinstance(data["start"], str))
    )


def _assign_each_file(c, d, keys, data):
    from ..media.decisions import record_mappings, record_parts
    from ..media.media_review import validate_consecutive_range

    chosen = data["mappings"]
    extras = data.get("extras") or []
    listed = {v["asset_id"] for v in c["report"].get("videos") or []}
    if not (
        isinstance(extras, list)
        and all(isinstance(f, str) for f in extras)
        and all(chosen.get(f) == [] for f in extras)
    ):
        raise HTTPException(422, "作为花絮的文件不能同时指定集")
    if not set(chosen) <= listed:
        raise HTTPException(409, "下载文件已变化，请刷新后重新选择")
    targets_by_key = {t["key"]: t for t in c["targets"]}
    wanted = [k for ks in chosen.values() for k in ks]
    if not set(wanted) <= keys:
        raise HTTPException(422, "请指定该单内的目标集")
    for ks in chosen.values():
        validate_consecutive_range(ks, targets_by_key)
    parts = data.get("parts") or {}
    if parts and any(t["key"] == "movie" for t in c["targets"]):
        raise HTTPException(422, "分段只用于剧集")
    for key, files in parts.items():
        if len(files) < 2 or sorted(files) != sorted(f for f, ks in chosen.items() if ks == [key]):
            raise HTTPException(422, f"{key} 的分段和所选文件对不上，请重新核对")
    if any(wanted.count(k) > 1 and k not in parts for k in wanted):
        raise HTTPException(422, "有两个文件指定了同一集，请重新核对")
    record_mappings(d, chosen, extras)
    record_parts(d, parts)


def _assign_a_run(c, d, data):
    from ..media.decisions import clear_mappings, record_sequence, sequence_from

    # 文件用报告里的 asset_id 指名；报告之后变了（任务删了、文件换了）就让页面重读。
    listed = {
        v["asset_id"]: v["relative"]
        for v in c["report"].get("videos") or []
    }
    files = data["files"]
    if any(f not in listed for f in files):
        raise HTTPException(409, "下载文件已变化，请刷新后重新选择")
    if data.get("start") is None:
        clear_mappings(d, [*files, *(listed[f] for f in files)])
    else:
        sequence = sequence_from(c["targets"], data["start"])
        if sequence is None:
            raise HTTPException(422, "请指定该单内的目标集")
        if len(files) > len(sequence):
            raise HTTPException(
                422,
                f"从这一集往后只有 {len(sequence)} 集，"
                f"选了 {len(files)} 个文件",
            )
        record_sequence(d, files, sequence)


def _settle_conflicts(library, c, action, data):
    """目标冲突的选择，返回写进记录的说明。"""
    from ..media import MediaError
    from ..media.conflicts import settle

    picks = data.get("conflicts")
    if not (isinstance(picks, list) and picks and all(isinstance(p, dict) for p in picks)):
        raise HTTPException(422, "请选择要处理的冲突")
    try:
        keys = settle(
            library.folder, library._config_for(c), c, c["decisions"], action, picks
        )
    except MediaError as exc:
        raise HTTPException(409, exc.message) from exc
    names = "、".join("电影" if k == "movie" else k for k in keys)
    if action == "keep_existing":
        return f"{names} 保留媒体库里的版本，忽略新下载的文件"
    return f"{names} 选择换成新下载的版本，等待入库"


def _settle_subtitles(c, action, data):
    """同名字幕留哪一份，返回写进记录的说明。"""
    from ..media import MediaError
    from ..media.conflicts import settle_subtitles

    picks = data.get("conflicts")
    if not (isinstance(picks, list) and picks and all(isinstance(p, dict) for p in picks)):
        raise HTTPException(422, "请选择要处理的字幕")
    try:
        keys = settle_subtitles(c, c["decisions"], action, picks)
    except MediaError as exc:
        raise HTTPException(409, exc.message) from exc
    names = "、".join("电影" if k == "movie" else k for k in keys)
    if action == "keep_subtitle":
        return f"{names} 保留媒体库里现有的字幕"
    return f"{names} 选择换成新匹配的字幕，等待写入"


def _settle_library_files(library, c, data):
    """入库预览里选的旧文件由新下载的换掉，返回写进记录的说明。"""
    from ..media import MediaError
    from ..media.conflicts import settle_library_files

    picks = data.get("replacements")
    if not (isinstance(picks, list) and picks and all(isinstance(p, dict) for p in picks)):
        raise HTTPException(422, "请选择要换掉的旧文件")
    row = library.store.one("SELECT payload FROM plans WHERE collection_id=?", (c["id"],))
    if not row:
        raise HTTPException(409, "请先生成入库预览")
    try:
        keys = settle_library_files(
            library.folder,
            library._config_for(c),
            {**c, "plex_files": library._plex_files(c)},
            c["decisions"],
            json.loads(row["payload"]),
            picks,
        )
    except MediaError as exc:
        raise HTTPException(409, exc.message) from exc
    names = "、".join("电影" if k == "movie" else k for k in keys)
    going = sum(bool(p.get("replace")) for p in picks)
    return f"{names} 选择换掉媒体库里的 {going} 个旧文件，等待入库" if going else f"{names} 保留旧文件"


def _settle_extras(c, action, data):
    """旧版特典里哪些留下、哪些随旧版移除，返回写进记录的说明。"""
    files = data.get("files")
    if not (isinstance(files, list) and files and all(isinstance(f, str) and f for f in files)):
        raise HTTPException(422, "请选择旧版特典")
    root = Path(c["library_root"])
    if any(not Path(f).is_relative_to(root) or ".." in Path(f).parts for f in files):
        raise HTTPException(422, "只能选择媒体库里的特典")
    kept = set(c["decisions"].get("kept_extras") or ())
    kept = kept | set(files) if action == "keep_extras" else kept - set(files)
    c["decisions"]["kept_extras"] = sorted(kept)
    return f"{len(files)} 个旧版特典" + ("保留在媒体库" if action == "keep_extras" else "随旧版移除")


class Decisions:
    def decide(self, cid, action, data):
        from ..media.core import source_matches, stamp, token
        from ..media.decisions import (
            forget_parts,
            record_hardsub,
            record_subtitle,
            record_subtitle_swap,
            record_waive,
        )
        from ..media.ledger import legacy_version_id

        if action in ("leave_out", "restore"):
            if self.collection(cid)["cancelled"]:
                raise inactive("片单已停止跟踪")
            if action == "leave_out":
                uncounted.leave_out(self, cid, data.get("key"))
            else:
                uncounted.restore(self, cid, [data.get("key")])
            return self.collection(cid)
        with self.guard:
            c = self.collection(cid)
            if c["cancelled"]:
                raise inactive("片单已停止跟踪")
            d = c["decisions"]
            keys = {t["key"] for t in c["targets"]}
            key = data.get("key")
            if action in ("waive", "hard_sub", "subtitle") and key not in keys:
                raise HTTPException(422, "请指定该单内的目标集")
            row = (
                next((r for r in c["report"].get("rows", []) if r["key"] == key), {})
                if key
                else {}
            )
            version_id = (
                row.get("version_id") or (legacy_version_id(cid, key) if key else None)
            )
            if (
                action in ("waive", "hard_sub", "subtitle")
                and "version_id" in data
                and data.get("version_id") != version_id
            ):
                raise HTTPException(409, "版本状态已变化，请刷新后重新操作")
            detail = str(key or data.get("relative", ""))
            if action in ("replace_existing", "keep_existing"):
                detail = _settle_conflicts(self, c, action, data)
            elif action in ("replace_subtitle", "keep_subtitle"):
                detail = _settle_subtitles(c, action, data)
            elif action == "replace_files":
                detail = _settle_library_files(self, c, data)
            elif action in ("keep_extras", "remove_extras"):
                detail = _settle_extras(c, action, data)
            elif action in ("skip_sidecars", "attach_sidecars"):
                d["skip_sidecars"] = action == "skip_sidecars"
                detail = (
                    "视频已有内封轨的语言只保留内封字幕"
                    if d["skip_sidecars"]
                    else "内封字幕以外，附带同语言的外挂字幕"
                )
            elif action == "waive":
                record_waive(d, key, version_id=version_id)
            elif action == "hard_sub":
                identity = row.get("source_identity")
                if not identity or identity != data.get("source_identity"):
                    raise HTTPException(409, "视频或任务状态已变化，请重新查看并确认")
                # 清理下载源后成品换了路径，凭文件本身的标识沿用这次确认。
                file = token(stamp(row["source"])) if source_matches(row) else None
                record_hardsub(d, key, identity, version_id=version_id, file=file)
            elif (
                action == "subtitle"
                and isinstance(data.get("candidate_id"), str)
                and data["candidate_id"]
            ):
                from ..media.subtitles import can_assign

                if not can_assign(self.folder, c, data["candidate_id"], key):
                    raise HTTPException(422, "该字幕候选不属于所选目标集，请核对集号")
                if spoken := data.get("language"):
                    if spoken not in ("zh-Hans", "zh-Hant", "zh"):
                        raise HTTPException(422, "请选择简体、繁体或中文")
                    d.setdefault("subtitle_languages", {})[data["candidate_id"]] = spoken
                record_subtitle(d, key, data["candidate_id"], version_id=version_id)
                record_subtitle_swap(d, key, data["candidate_id"])
            elif (
                action == "map"
                and isinstance(data.get("relative"), str)
                and data["relative"]
                and isinstance(data.get("keys"), list)
                and all(isinstance(k, str) for k in data["keys"])
                and set(data["keys"]) <= keys
            ):
                forget_parts(d, [data["relative"]])
                d.setdefault("mappings", {})[data["relative"]] = data["keys"]
            elif action == "resequence" and _assigns_each_file(data):
                _assign_each_file(c, d, keys, data)
            elif action == "resequence" and _assigns_a_run(data):
                _assign_a_run(c, d, data)
            else:
                raise HTTPException(422, "不支持的处理动作或目标")
            stamp = self.utcnow()
            with self.store.tx() as run:
                run(
                    "UPDATE collections SET decisions=?,next_run=0,updated=? WHERE id=?",
                    (dump(d), stamp, cid),
                )
                self.log(
                    run,
                    cid,
                    {
                        "resequence": "map",
                        "replace_existing": "version_chosen",
                        "keep_existing": "version_chosen",
                        "replace_files": "version_chosen",
                        "replace_subtitle": "subtitle_chosen",
                        "keep_subtitle": "subtitle_chosen",
                        "keep_extras": "extras_chosen",
                        "remove_extras": "extras_chosen",
                        "skip_sidecars": "subtitle_chosen",
                        "attach_sidecars": "subtitle_chosen",
                    }.get(action, action),
                    detail,
                    now=stamp,
                )
            self.changed.set()
        if action in ("map", "resequence", "replace_existing", "keep_existing"):
            self.invalidate_reviews(cid)
        return self.collection(cid)
