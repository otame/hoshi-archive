"""Preview a package outside the live candidate pool and commit one reviewed season."""

import hashlib
import json
import re
import subprocess
import unicodedata
from collections import defaultdict
from pathlib import Path, PurePosixPath

from fastapi import HTTPException

from ..bd_structure import titles_of
from ..orders import follows_broadcast
from ..transfers.season_pack import bonus_material, seasons_in
from .arc_mapping import map_subtitle_pack, subtitle_title_conflict
from .core import PASSWORD_CODES, MediaError, infer_keys, source_keys, token
from .library_subtitles import (
    MIN_LINES,
    beside,
    by_episode,
    content_episode,
    spoken_language,
    spoken_lines,
)
from .publish import owns_file
from .release_assets import written_suffix
from .season_subtitles import numbered_member, pack_script, paired_number
from .subtitles import (
    TEXT,
    coverage,
    coverage_text,
    database,
    opening_lines,
    pool,
    purpose,
    settled_languages,
)

RECEIPT = "season-package-preview-v1"
# Which archives could not be previewed, shared by every collection that finds them.
FAILURES = "__pack_previews__"
SCRIPTS = ("zh-Hans", "zh-Hant", "zh")


def staged_collection(collection, identity):
    return {
        **collection,
        "subtitle_preview": True,
        "id": "preview:"
        + token(
            [collection["id"], identity, collection["targets"], collection["order"]]
        ),
    }


def _episode_hint(item, collection):
    key = item.get("key")
    if key:
        return key
    named, reason = infer_keys(item["label"])
    if len(named) == 1:
        return named[0]
    if named or reason == "MAPPING_CONFLICT":
        return None
    if collection["work"]["kind"] == "movie":
        return "movie"
    if len({t.get("season") for t in collection["targets"]}) > 1:
        if not follows_broadcast(collection):
            return None
        keys, _ = source_keys(item["label"], collection)
        return keys[0] if len(keys) == 1 else None
    number = numbered_member(item["label"])
    matches = [t["key"] for t in collection["targets"] if t.get("episode") == number]
    if len(matches) == 1 and follows_broadcast(collection):
        return matches[0]
    return None


def _bonus_season(collection):
    """The season that decides what counts as a bonus: in a season of specials they do not."""
    wanted = {t.get("season") for t in collection["targets"]}
    if 0 in wanted or collection.get("specials_as_episodes"):
        return 0
    return next(iter(wanted)) if len(wanted) == 1 else None


def _is_bonus(label, collection):
    member = unicodedata.normalize("NFKC", label).replace("\\", "/")
    return bool(bonus_material(member, _bonus_season(collection), collection.get("work")))


def _own_bonus(items, collection):
    """Whether "SP" in the package's name is about members that say so themselves, next to a
    regular run of episodes. Otherwise it speaks for every file in the package."""
    bonus = {i["id"] for i in items if _is_bonus(i["label"], collection)}
    regular = {_episode_hint(i, collection) for i in items if i["id"] not in bonus} - {None}
    return bool(bonus) and len(regular) >= 3


def _season_dialogue(rows):
    """Dialogue of the show's episodes already in the library, over all of its seasons."""
    folders = {
        Path(r["destination"]).parent
        for r in rows
        if r.get("published") and r.get("destination") and r["key"] != "movie"
    }
    shows = {f.parent for f in folders if re.fullmatch(r"(?i)S\d+|Season \d+", f.name)}
    found = defaultdict(list)
    for show in shows:
        try:
            seasons = [f for f in show.iterdir() if f.is_dir() and not f.is_symlink()]
            files = [p for f in seasons for p in f.iterdir() if p.suffix.lower() in TEXT]
        except OSError:
            continue
        for path in sorted(files)[:600]:
            keys, _ = infer_keys(path.name)
            if len(keys) == 1 and not path.is_symlink():
                if len(lines := spoken_lines(path)) >= MIN_LINES:
                    found[keys[0]].append(lines)
    return found


def _season_doubt(item, archive, collection, known):
    """Why a member that only matches by its number may be another season's episode. The
    first season goes without a number by custom; a later one has to be shown."""
    wanted = {t.get("season") for t in collection["targets"]}
    season = next(iter(wanted)) if len(wanted) == 1 else None
    if not season or season == 1 or item.get("season_matched") or not item.get("hint"):
        return ""
    if paired_number(item["label"]):
        return ""
    member = unicodedata.normalize("NFKC", item["label"]).replace("\\", "/")
    if any(
        seasons_in(unicodedata.normalize("NFKC", part))
        for part in (archive, item.get("attribution") or "", *member.split("/"))
    ):
        return ""
    if item.get("path") and (actual := content_episode(item["path"], known)):
        if int(actual[1:].split("E")[0]) == season:
            return ""
        return f"对白与媒体库里 {actual} 的字幕一致，不是第 {season} 季的"
    return f"没有标明是第几季，只对上了集号。请核对对白确实是第 {season} 季的"


def _review_reason(archive, label, collection, own_bonus=False):
    """Intersect the scopes of a multi-season package, its subfolders and its member."""
    wanted = {t.get("season") for t in collection["targets"]}
    member = PurePosixPath(unicodedata.normalize("NFKC", label).replace("\\", "/"))
    archive = unicodedata.normalize("NFKC", archive)
    # A complete pack can explicitly include bonus material alongside the main series.
    mixed_bonus = re.search(r"[+&]|含|附带|附帶|\b(?:with|and)\b", archive, re.I)
    work = collection.get("work")
    if _is_bonus(label, collection) or (
        bonus_material(archive, _bonus_season(collection), work)
        and not mixed_bonus
        and not own_bonus
    ):
        return "片头、片尾或特典，需手动核对"
    scopes = [s for part in (archive, *member.parts) if (s := seasons_in(part))]
    if not scopes:
        return ""
    common = set.intersection(*scopes)
    if not common:
        return "包名、目录与文件的季号不一致"
    if len(common) != 1:
        return "包含多个季度，文件未标明所属季"
    if not common <= wanted:
        return "该文件的季号不属于当前片单"
    return ""


def _disallowed(item, policy):
    lang = item["language"]
    if policy.get("strict_simplified") and lang in ("und", "zh"):
        # The user can still say which one it is.
        lang = "zh-Hans"
    if item.get("invalid") or item["purpose"] == "partial":
        return "非完整对白或字幕内容无效"
    if lang in ("en", "ja") or (
        lang == "zh-Hant" and not policy.get("allow_traditional", True)
    ):
        return "字幕语言与片单要求不符"
    if policy.get("strict_simplified") and lang != "zh-Hans":
        return "片单要求简体中文"
    return ""


def _coverage(item, row):
    try:
        duration = float(row.get("duration_seconds") or 0)
    except (TypeError, ValueError):
        return None
    if found := coverage(item, duration):
        found["text"] = coverage_text(found, duration)
    return found


def _state(item, row):
    return (_coverage(item, row) or {}).get("state")


def _too_long(item, row):
    return _state(item, row) == "body"


def _overruns(items, row):
    """哪几份字幕在这一集里会超出片长：``{字幕: {state, text}}``。"""
    found = ((item["id"], _coverage(item, row)) for item in items if not item["unavailable"])
    return {i: {"state": c["state"], "text": c["text"]} for i, c in found if c}


def _existing_files(db, items, row, episodes):
    """媒体库里这一集旁边已有的字幕，和内容其实属于哪一集。"""
    if not row.get("published") or not row.get("destination"):
        return []
    hashes = {}
    for item in items:
        hashes.setdefault(item["sha256"], []).append(item["id"])
    found = []
    for path in beside(row["destination"]):
        lang = spoken_language(path)
        try:
            sha = hashlib.sha256(path.read_bytes()).hexdigest()
        except OSError:
            continue
        actual = content_episode(path, episodes)
        found.append(
            {
                "name": path.name,
                "language": lang or "und",
                "managed": owns_file(db, path),
                "same": hashes.get(sha, []),
                "content_key": actual if actual != row["key"] else None,
            }
        )
    return found


def make_draft(library, collection, name, result):
    items = []
    grouped = defaultdict(list)
    arc_hints = map_subtitle_pack(result["items"], collection)
    targets_by_key = {t["key"]: t for t in collection.get("targets") or ()}
    wanted_seasons = {t.get("season") for t in collection.get("targets") or ()}
    own_bonus = _own_bonus(result["items"], collection)
    settled = settled_languages(pool(library.folder, collection), collection["decisions"])
    strict = (collection.get("policy") or {}).get("strict_simplified")
    known = None
    for original in result["items"]:
        item = dict(original)
        if purpose(name, titles_of(collection.get("work"))) == "partial":
            item["purpose"] = "partial"
        script = item.get("package_script") or pack_script(name)
        if item["language"] in ("und", "zh") and script in ("zh-Hans", "zh-Hant"):
            item.update(language=script, language_source="package")
        if item["language"] in ("und", "zh") and item.get("sha256") in settled:
            item.update(language=settled[item["sha256"]], language_source="inherited")
        item["hint"] = _episode_hint(item, collection)
        item["bonus"] = _is_bonus(item["label"], collection)
        item["review_reason"] = _review_reason(name, item["label"], collection, own_bonus)
        if item["id"] in arc_hints:
            arc_key, arc_reason = arc_hints[item["id"]]
            if arc_key and not item["hint"]:
                item["hint"] = arc_key
            if (
                arc_key
                and not arc_reason
                and item["review_reason"] == "包含多个季度，文件未标明所属季"
                and (targets_by_key.get(arc_key) or {}).get("season") in wanted_seasons
            ):
                item["review_reason"] = ""
            if arc_reason and not item["review_reason"]:
                item["review_reason"] = arc_reason
        elif item["hint"] and not item["review_reason"]:
            conflict = subtitle_title_conflict(
                item["label"],
                targets_by_key.get(item["hint"]),
                collection.get("targets") or (),
                work=collection.get("work"),
            )
            if conflict:
                item["review_reason"] = conflict
        if item["hint"] and not item["review_reason"] and wanted_seasons - {0, 1, None}:
            if known is None:
                known = _season_dialogue(collection["report"].get("rows", []))
            if doubt := _season_doubt(item, name, collection, known):
                item.update(review_reason=doubt, season_open=True)
        item["unavailable"] = _disallowed(item, collection.get("policy") or {})
        item["needs_language"] = bool(strict and item["language"] in ("und", "zh"))
        if item["needs_language"] and not item["review_reason"]:
            item["review_reason"] = "片单要求简体中文，请先指定这份字幕的语言"
        items.append(item)
        if item["hint"] and not item["unavailable"] and not item["review_reason"]:
            grouped[item["hint"]].append(item)
    if not items:
        message = (
            "。".join(dict.fromkeys(i["message"] for i in result["issues"]))
            or "压缩包中未找到可读取的字幕"
        )
        code = next(
            (i["code"] for i in result["issues"] if i.get("code") in PASSWORD_CODES),
            None,
        )
        raise HTTPException(
            422, {"code": code, "message": message} if code else message
        )
    from .decisions import chosen_subtitle_id
    from .ledger import legacy_version_id

    current_rows = {r["key"]: r for r in collection["report"].get("rows", [])}
    decisions = {}
    for target in collection["targets"]:
        key = target["key"]
        vid = (current_rows.get(key) or {}).get("version_id") or legacy_version_id(
            collection["id"], key
        )
        selected_id = chosen_subtitle_id(collection["decisions"], key, version_id=vid)
        if selected_id:
            decisions[key] = selected_id
    rows = []
    episodes = by_episode(items) if len(grouped) > 1 else {}
    with database(library.folder) as db:
        existing = {
            key: _existing_files(db, items, row, episodes) for key, row in current_rows.items()
        }
    for target in collection["targets"]:
        key = target["key"]
        current = current_rows.get(key, {})
        keep = bool(decisions.get(key) or current.get("subtitle_satisfied"))
        # 片外还有对白的要人看过才选用；已经在库里的那一份不用再选一遍。
        beside_now = existing.get(key, [])
        present = {i for f in beside_now if not f["content_key"] for i in f["same"]}
        candidates = [
            item for item in grouped[key]
            if _state(item, current) not in {"body", "review"} and item["id"] not in present
        ]
        def rank(item):
            return (
                {"zh-Hans": 0, "zh": 1, "zh-Hant": 2}.get(item["language"], 3),
                not item.get("season_matched"),
            )

        if candidates:
            best_rank = min(map(rank, candidates))
            candidates = [item for item in candidates if rank(item) == best_rank]
        # 只有用户确认过的字幕才默认保留。自动选上的内封或同目录字幕不拦预选：
        # 用户特意读了这个包，就是想换成包里的字幕（石纪元每集都有内封简体时，
        # 读了整季字幕包却一集都没预选）。
        selected = (
            candidates[0]["id"]
            if not decisions.get(key) and len({i["sha256"] for i in candidates}) == 1
            else ""
        )
        rows.append(
            {
                "key": key,
                "title": target.get("title", ""),
                "keep": keep,
                "selected": selected,
                "duration": current.get("duration_seconds"),
                "existing": (current.get("subtitle") or {}).get("label", ""),
                "existing_files": beside_now,
                "overruns": _overruns(items, current),
            }
        )
    draft = {
        "id": token(
            [collection["id"], name, [(i["id"], i["hint"]) for i in items], decisions]
        )[:32],
        "name": name,
        "items": items,
        "rows": rows,
        "baseline": dict(decisions),
        "issues": result["issues"],
        "confirmed": False,
    }
    with database(library.folder) as db:
        db.execute(
            "INSERT OR REPLACE INTO requests VALUES(?,?,'preview',?,?)",
            (
                collection["id"],
                RECEIPT,
                json.dumps(draft, ensure_ascii=False),
                library.now(),
            ),
        )
    return public(draft)


def latest(folder, cid):
    with database(folder) as db:
        row = db.execute(
            "SELECT result FROM requests WHERE collection=? AND id=?", (cid, RECEIPT)
        ).fetchone()
        return json.loads(row[0]) if row else None


def current(library, cid):
    """上次的匹配预览。片长照现在的报告更新：预览以后才确认了正片时，不能沿用旧时长。"""
    draft = latest(library.folder, cid)
    if not draft:
        return None
    reports = {r["key"]: r for r in library.collection(cid)["report"].get("rows", [])}
    items = {item["id"]: item for item in draft["items"]}
    if draft["confirmed"]:
        for row in draft["rows"]:
            if row["selected"]:
                row["written"] = _written_state(
                    draft, row["key"], row["selected"], reports.get(row["key"]) or {}
                )
        return public(draft)
    for row in draft["rows"]:
        found = reports.get(row["key"]) or {}
        row["duration"] = found.get("duration_seconds")
        row["overruns"] = _overruns(draft["items"], found)
        if row["selected"] and _too_long(items[row["selected"]], found):
            row["selected"] = ""
    return public(draft)


def public(draft):
    if not draft:
        return None
    return {
        k: v for k, v in draft.items() if k not in ("items", "baseline", "applied")
    } | {
        "items": [
            {
                "written_as": written_suffix(item, chosen=True) if item.get("path") else None,
            } | {
                k: v
                for k, v in item.items()
                if k
                in (
                    "id",
                    "label",
                    "source",
                    "attribution",
                    "post",
                    "language",
                    "language_source",
                    "language_conflict",
                    "needs_language",
                    "bonus",
                    "season_open",
                    "sha256",
                    "purpose",
                    "end",
                    "preview",
                    "hint",
                    "review_reason",
                    "unavailable",
                )
            }
            for item in draft["items"]
        ]
    }


def _applied_id(draft_id, key, aid):
    return token(["review", draft_id, key, aid])[:24]


def _written_state(draft, key, aid, row):
    """确认以后这份字幕走到哪一步：匹配成功不等于已经写进媒体库。"""
    if (row.get("subtitle") or {}).get("id") != _applied_id(draft["id"], key, aid):
        return "pending"
    if row.get("subtitle_conflicts"):
        return "blocked"
    return "written" if row.get("subtitle_published") else "pending"


def opening(library, cid, key, item_id):
    """The first lines of the episode as it is now and of one candidate, side by side."""
    c = library.collection(cid)
    draft = latest(library.folder, cid)
    item = next((i for i in (draft or {}).get("items", ()) if i["id"] == item_id), None)
    row = next((r for r in c["report"].get("rows", []) if r["key"] == key), None)
    if not item or key not in {t["key"] for t in c["targets"]}:
        raise HTTPException(404, "预览已更换，请重新打开当前匹配结果")
    config = library._config_for(c)
    current = {"label": "", "lines": [], "message": "这一集现在没有能读出对白的字幕"}
    for label, path, track in _current_dialogue(row or {}):
        try:
            lines = opening_lines(path, config, track)
        except (MediaError, OSError, ValueError, subprocess.SubprocessError):
            continue
        if lines:
            current = {"label": label, "lines": lines, "message": ""}
            break
    try:
        lines = opening_lines(item["path"], config)
    except (MediaError, OSError):
        lines = []
    return {
        "key": key,
        "current": current,
        "candidate": {
            "label": item["label"],
            "lines": lines,
            "message": "" if lines else "这份字幕读不出对白",
        },
    }


def _current_dialogue(row):
    """Where the dialogue of an episode can be read now: ``(label, path, track)``."""
    video = next(
        (p for k in ("destination", "source") if (p := row.get(k)) and Path(p).is_file()), None
    )
    if not video:
        return
    for path in beside(video):
        yield path.name, path, None
    for option in row.get("candidates") or ():
        if option.get("source") == "embedded" and not option.get("bitmap"):
            yield "内封 " + option["label"], video, option["id"].removeprefix("track:")


def failure_id(source, address):
    return token([source, address])


def record_failure(library, source, address, message=None):
    """Remember why an online archive could not be previewed; a later success clears it."""
    ident = failure_id(source, address)
    with database(library.folder) as db:
        if message is None:
            db.execute("DELETE FROM requests WHERE collection=? AND id=?", (FAILURES, ident))
            return
        db.execute(
            "INSERT OR REPLACE INTO requests VALUES(?,?,'failed',?,?)",
            (FAILURES, ident, json.dumps(message, ensure_ascii=False), library.now()),
        )


def failures(library):
    with database(library.folder) as db:
        return {
            row["id"]: {"at": row["updated"], "message": json.loads(row["result"])}
            for row in db.execute(
                "SELECT id,result,updated FROM requests WHERE collection=?", (FAILURES,)
            )
        }


def confirm(library, cid, draft_id, choices, overrides, keep_old=(), languages=None):
    with library.guard:
        c = library.collection(cid)
        if c["cancelled"] or c.get("state") != "active":
            raise HTTPException(409, "请先恢复片单")
        draft = latest(library.folder, cid)
        if not draft or draft["id"] != draft_id:
            raise HTTPException(409, "预览已更换，请重新打开当前匹配结果")
        if (
            not isinstance(choices, dict)
            or not choices
            or not isinstance(overrides, list)
        ):
            raise HTTPException(422, "请至少选中一条集数匹配")
        targets = {t["key"] for t in c["targets"]}
        if (
            not all(isinstance(i, str) for i in overrides)
            or not set(choices) <= targets
            or not set(overrides) <= choices.keys()
            or not isinstance(keep_old, (list, tuple))
            or not all(isinstance(i, str) for i in keep_old)
            or not set(keep_old) <= choices.keys()
        ):
            raise HTTPException(422, "所选集数超出当前片单")
        languages = languages or {}
        if (
            not isinstance(languages, dict)
            or not set(languages) <= set(choices.values())
            or not all(v in SCRIPTS for v in languages.values())
        ):
            raise HTTPException(422, "请为选中的字幕指定简体、繁体或中文")
        fingerprint = token(
            [choices, sorted(keep_old), languages]
            if languages
            else [choices, sorted(keep_old)] if keep_old else choices
        )
        if draft["confirmed"]:
            if draft.get("applied") == fingerprint:
                return {"confirmed": len(choices)}
            raise HTTPException(409, "此预览已确认，请重新选择字幕包")
        from .decisions import chosen_subtitle_id, record_subtitle, record_subtitle_swap
        from .ledger import legacy_version_id

        assets = {item["id"]: item for item in draft["items"]}
        reports = {r["key"]: r for r in c["report"].get("rows", [])}
        writes = []
        applied = {}
        versions = {}
        used = set()
        for key, aid in choices.items():
            item = assets.get(aid) if isinstance(aid, str) else None
            if (
                not item
                or aid in used
                or item["unavailable"]
                or _too_long(item, reports.get(key, {}))
            ):
                raise HTTPException(
                    422, "匹配中有重复、不可用或时间轴超长的字幕，请核对"
                )
            if spoken := languages.get(aid):
                item = {**item, "language": spoken, "language_source": "user"}
                if item["purpose"] == "unknown":
                    item["purpose"] = "dialogue"
                if reason := _disallowed(item, c.get("policy") or {}):
                    raise HTTPException(422, reason)
            elif item.get("needs_language"):
                raise HTTPException(422, "片单要求简体中文，请先指定这些字幕的语言")
            if (
                item.get("review_reason") or item["hint"] and item["hint"] != key
            ) and key not in overrides:
                raise HTTPException(422, "字幕文件名与集号不一致，请在预览中手动指定")
            if _state(item, reports.get(key, {})) == "review" and key not in overrides:
                raise HTTPException(422, "字幕在片外还有对白，请在预览中核对后手动指定")
            new_id = _applied_id(draft_id, key, aid)
            version_id = (reports.get(key) or {}).get("version_id") or legacy_version_id(
                cid, key
            )
            current_choice = chosen_subtitle_id(
                c["decisions"], key, version_id=version_id
            )
            if current_choice not in (draft["baseline"].get(key), new_id):
                raise HTTPException(409, "该集的字幕选择已在别处更新，请重新预览")
            used.add(aid)
            chosen = {**item, "id": new_id, "key": key, "reviewed_for": key}
            writes.append((cid, new_id, json.dumps(chosen, ensure_ascii=False)))
            applied[key] = new_id
            versions[key] = version_id
        # These candidates are invisible to the worker until the core transaction
        # explicitly selects their per-episode IDs. Either write can be retried.
        with database(library.folder) as db:
            db.executemany("INSERT OR REPLACE INTO subtitles VALUES (?,?,?)", writes)
        for key, new_id in applied.items():
            record_subtitle(c["decisions"], key, new_id, version_id=versions[key])
            record_subtitle_swap(c["decisions"], key, new_id, keep=key in keep_old)
        stamp = library.utcnow()
        with library.store.tx() as run:
            run(
                "UPDATE collections SET decisions=?,updated=?,next_run=0 WHERE id=?",
                (json.dumps(c["decisions"], ensure_ascii=False), stamp, cid),
            )
            library.log(
                run,
                cid,
                "subtitle_confirm",
                f"已确认 {len(applied)} 集字幕匹配",
                now=stamp,
            )
        for item in draft["items"]:
            if item["id"] in languages:
                item.update(language=languages[item["id"]], language_source="user")
        draft.update(confirmed=True, applied=fingerprint)
        for row in draft["rows"]:
            row["selected"] = choices.get(row["key"], "")
        with database(library.folder) as db:
            db.execute(
                "UPDATE requests SET result=?,updated=? WHERE collection=? AND id=?",
                (json.dumps(draft, ensure_ascii=False), library.now(), cid, RECEIPT),
            )
        library.changed.set()
        return {"confirmed": len(applied)}
