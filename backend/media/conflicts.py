"""目标冲突：新下载的一集要放的位置上已经有另一个文件时，对比两个文件，由用户选留哪个。

``replace_existing``：记下「用这个下载换掉那个文件」，由入库流程替换。旧文件先移开，新文件
入库成功后才删，失败就放回（见 ``replace.py``）。
``keep_existing``：把现有文件登记到这张片单，并忽略这个下载文件。只登记不忽略的话，下载文件
下一轮还会来争同一个位置。

选择同时认准两个文件的标识，任何一个变了就要重新选。
"""

from pathlib import Path

from ..release_groups import credited_groups
from .adoption import adopt
from .core import MediaError, probe, source_matches, stamp, token
from .decisions import record_mappings, record_subtitle_choices
from .ledger import classify_source_text
from .plan_summary import describe_tracks
from .publish import _path_key, library_root, source_roots
from .replace import _outside_videos, plan_occupant, season_of, version_folders
from .source_files import nearby_subtitles
from .subtitles import database
from .workflow import _embedded, _media_is_bd, _with_track_languages

STALE = "文件已变化，请刷新后重新选择"


def _entries(collection):
    """冲突的集按下载文件归到一起：一个文件可以包含几集。"""
    found = {}
    for row in (collection.get("report") or {}).get("rows") or ():
        if row.get("conflict") and row.get("source") and row.get("destination"):
            found.setdefault(row["source_identity"], []).append(row)
    return list(found.values())


def _side(path, tier="", group=""):
    path = Path(path)
    return {
        "path": str(path),
        "size": path.stat().st_size,
        "tier": tier if tier != "outside" else "",
        "release_group": group,
    }


def _spoken(options):
    """对白字幕的语言，按出现的先后，不重复。"""
    return list(
        dict.fromkeys(
            str(o.get("language") or "und") for o in options if o.get("purpose") != "partial"
        )
    )


def _inspect(side, config, roots):
    """补上画面和字幕信息，读不出来时写明原因。返回它是不是一个读得出来的视频；
    本机没有 ffprobe 时不下结论。"""
    side["sidecars"] = _spoken(nearby_subtitles(Path(side["path"]), roots))
    try:
        streams = probe(Path(side["path"]), config)["streams"]
    except (MediaError, OSError) as exc:
        known = isinstance(exc, MediaError)
        side["problem"] = exc.message if known else "文件不可读"
        return known and exc.code == "PROBE_UNAVAILABLE"
    video = next((s for s in streams if s.get("codec_type") == "video"), {})
    tracks = describe_tracks(streams, side["path"])
    side["width"], side["height"] = video.get("width"), video.get("height")
    side["codec"] = video.get("codec_name")
    side["fps"] = tracks["fps"]
    side["audio"] = tracks["audio"]
    side["audio_channels"] = tracks["audio_channels"]
    side["subtitles"] = _spoken(_embedded(_with_track_languages(streams, side["path"])))
    if side["tier"] in {"", "unknown"} and _media_is_bd({"streams": streams}):
        side["tier"] = "bdrip"
    return True


def _ledger(data_dir, cid, keys, dest):
    """登记着这个文件的版本，以及这张片单里已经登记了别的文件的集。"""
    marks = ",".join("?" for _ in keys)
    with database(data_dir) as db:
        version = db.execute(
            "SELECT * FROM episode_versions WHERE state='installed' AND dest=? "
            "ORDER BY collection=? DESC, updated DESC",
            (dest, cid),
        ).fetchone()
        held = {
            r["target"]: r["dest"]
            for r in db.execute(
                f"""SELECT target, dest FROM published WHERE collection=? AND target IN ({marks})
                    UNION SELECT target, dest FROM episode_versions
                    WHERE state='installed' AND collection=? AND target IN ({marks})""",
                (cid, *keys, cid, *keys),
            )
        }
    return dict(version) if version else {}, held


def _duplicates(data_dir, collection, root, keys, dest):
    """同一集的别的外部文件。现有文件登记成 BD 以后，它们会被当成旧版本清掉。"""
    listings, names = {}, set()
    with database(data_dir) as db:
        for folder in version_folders(dest, season_of(keys[0]), Path(root).resolve()):
            for video, covered in _outside_videos(db, folder, collection, listings).items():
                if _path_key(video) != _path_key(dest) and set(keys) & set(covered):
                    names.add(video.name)
    return sorted(names)


def _keep_blocked(data_dir, collection, root, keys, dest, held):
    if elsewhere := [k for k in keys if held.get(k, str(dest)) != str(dest)]:
        return f"{'、'.join(elsewhere)} 已经登记了媒体库里的另一个文件"
    if set(keys) <= held.keys():
        return None
    if names := _duplicates(data_dir, collection, root, keys, dest):
        return "媒体库里这一集还有别的文件，请先留下一个：" + "、".join(names)
    return None


def _entry(data_dir, config, collection, rows):
    """一处冲突，文件已经不在或变了时返回 ``None``。"""
    row, keys = rows[0], [r["key"] for r in rows]
    dest = Path(row["destination"])
    if not source_matches(row) or dest.is_symlink() or not dest.is_file():
        return None
    groups, reason = plan_occupant(data_dir, collection, row["key"], keys, dest)
    version, held = _ledger(data_dir, str(collection["id"]), keys, str(dest))
    tier = version.get("tier") or "unknown"
    root = library_root(config, collection)
    if tier == "unknown":
        roots = [*source_roots(data_dir, config), root]
        tier = classify_source_text(str(dest), roots=[str(r) for r in roots if r])
        tier = {"bd": "bdrip"}.get(tier, tier) or "unknown"
    group = version.get("release_group") or next(iter(credited_groups(dest.name)), "")
    foreign = not groups and "归片单" in reason
    return {
        "keys": keys,
        "source_identity": row["source_identity"],
        "existing_identity": token(stamp(dest)),
        "incoming": _side(row["source"], row.get("tier") or "", row.get("release_group") or ""),
        "existing": {**_side(dest, tier, group), "managed": bool(version)},
        "removes": sorted({p for g in groups for p in g["files"]}),
        "replace_blocked": reason or None,
        "keep_blocked": (
            reason if foreign else _keep_blocked(data_dir, collection, root, keys, dest, held)
        ),
    }


def compare(data_dir, config, collection, key=None):
    """这张片单的冲突。给了 ``key`` 时只看这一集，也读出新下载的文件的画面和字幕。"""
    items = []
    roots = [*source_roots(data_dir, config), library_root(config, collection)]
    for rows in _entries(collection):
        if key is not None and key not in {r["key"] for r in rows}:
            continue
        try:
            item = _entry(data_dir, config, collection, rows)
        except OSError:
            item = None  # 目录暂时读不到：下一次再看。
        if item is None:
            continue
        # 保留一个坏文件，这一集就两头落空：下载已经忽略，现有的又通不过核验。
        if not _inspect(item["existing"], config, roots) and not item["keep_blocked"]:
            item["keep_blocked"] = "现有文件读不出视频内容，可能已经损坏"
        if key is not None:
            _inspect(item["incoming"], config, roots)
        items.append(item)
    return items


def settle(data_dir, config, collection, decisions, action, picks):
    """按用户的选择改 ``decisions``，返回涉及的集。有一处对不上就整批不动。"""
    current = {i["source_identity"]: i for i in compare(data_dir, config, collection)}
    rows = {r[0]["source_identity"]: r[0] for r in _entries(collection)}
    chosen = []
    for pick in picks:
        item = current.get(pick.get("source_identity"))
        if item is None or item["existing_identity"] != pick.get("existing_identity"):
            raise MediaError("CONFLICT_CHANGED", STALE)
        blocked = item["replace_blocked" if action == "replace_existing" else "keep_blocked"]
        if blocked:
            raise MediaError("CONFLICT_BLOCKED", f"{'、'.join(item['keys'])}：{blocked}")
        chosen.append(item)
    if action == "replace_existing":
        decisions["replace_existing"] = {
            **(decisions.get("replace_existing") or {}),
            **{i["source_identity"]: i["existing_identity"] for i in chosen},
        }
    else:
        _keep(data_dir, config, collection, decisions, chosen, rows)
    return [k for i in chosen for k in i["keys"]]


def settle_subtitles(collection, decisions, action, picks):
    """用户选了哪份同名字幕留在媒体库里。文件和报告里的对不上就整批不动。"""
    names = ("source_identity", "existing_identity")
    listed = {
        tuple(item[n] for n in names): (row["key"], item)
        for row in (collection.get("report") or {}).get("rows") or ()
        for item in row.get("subtitle_conflicts") or ()
    }
    chosen = []
    for pick in picks:
        key, item = listed.get(tuple(pick.get(n) for n in names), (None, None))
        path = Path(item["path"]) if item else None
        if not path or not path.is_file() or token(stamp(path)) != item["existing_identity"]:
            raise MediaError("CONFLICT_CHANGED", STALE)
        if action == "keep_subtitle" and item.get("keep_blocked"):
            raise MediaError("CONFLICT_BLOCKED", f"{key}：{item['keep_blocked']}")
        chosen.append((key, item))
    record_subtitle_choices(decisions, action, [item for _, item in chosen])
    return list(dict.fromkeys(key for key, _ in chosen))


def _keep(data_dir, config, collection, decisions, chosen, rows):
    entries = []
    for item in chosen:
        existing = item["existing"]
        _, held = _ledger(data_dir, str(collection["id"]), item["keys"], existing["path"])
        entries += [
            {
                "key": key,
                "path": existing["path"],
                "tier": existing["tier"],
                "release_group": existing["release_group"],
            }
            for key in item["keys"]
            if key not in held
        ]
    if entries:
        adopt(data_dir, config, collection, entries)
    ignored = (rows[i["source_identity"]] for i in chosen)
    record_mappings(decisions, {f"{r['transfer_id']}:{r['relative']}": [] for r in ignored})
