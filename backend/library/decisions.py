"""用户对片单里某一集、某个文件的决定：放行、确认硬字幕、选字幕、指定或重排集号，
以及目标冲突时留哪个文件。"""

from fastapi import HTTPException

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
    from ..media.decisions import record_mappings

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
    wanted = [k for ks in chosen.values() for k in ks]
    if not set(wanted) <= keys:
        raise HTTPException(422, "请指定该单内的目标集")
    if len(set(wanted)) != len(wanted):
        raise HTTPException(422, "有两个文件指定了同一集，请重新核对")
    record_mappings(d, chosen, extras)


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


class Decisions:
    def decide(self, cid, action, data):
        from ..media.decisions import record_hardsub, record_subtitle, record_waive
        from ..media.ledger import legacy_version_id

        with self.guard:
            c = self.collection(cid)
            if c["cancelled"]:
                raise HTTPException(409, "片单已停止跟踪")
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
            elif action == "waive":
                record_waive(d, key, version_id=version_id)
            elif action == "hard_sub":
                identity = row.get("source_identity")
                if not identity or identity != data.get("source_identity"):
                    raise HTTPException(409, "视频或任务状态已变化，请重新查看并确认")
                record_hardsub(d, key, identity, version_id=version_id)
            elif (
                action == "subtitle"
                and isinstance(data.get("candidate_id"), str)
                and data["candidate_id"]
            ):
                from ..media.subtitles import can_assign

                if not can_assign(self.folder, c, data["candidate_id"], key):
                    raise HTTPException(422, "该字幕候选不属于所选目标集，请核对集号")
                record_subtitle(d, key, data["candidate_id"], version_id=version_id)
            elif (
                action == "map"
                and isinstance(data.get("relative"), str)
                and data["relative"]
                and isinstance(data.get("keys"), list)
                and all(isinstance(k, str) for k in data["keys"])
                and set(data["keys"]) <= keys
            ):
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
                    }.get(action, action),
                    detail,
                    now=stamp,
                )
            self.changed.set()
        if action in ("map", "resequence", "replace_existing", "keep_existing"):
            self.invalidate_reviews(cid)
        return self.collection(cid)
