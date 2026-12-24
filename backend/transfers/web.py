"""一次性获取 WEB 电影或已完结的剧集，复用收藏片单、下载器和媒体检查。"""

import re
from pathlib import Path

from ..activity import TRANSFER_STATES
from ..bd_structure import bonus_material, episode_evidence, seasons_in
from ..media.decisions import effective_keys
from ..media.ledger import classify_release_source
from ..release_seasons import named_part, part_offset
from ..release_titles import CHAPTER, film_marked, other_chapter, plain_text
from ..settings import library_root_for
from . import season_pack
from .sources import classify, digest, merge_items
from .store import db, dumps, load
from .torrents import TransferError

SOURCES = ("nyaa", "dmhy", "mikan")


def invalid(message):
    raise TransferError("INVALID_WEB", message, 422)


def require_archive(collection, config):
    if collection.get("kind", "archive") != "archive":
        invalid("不能将 WEB 收藏下载添加到追更片单")
    kind = collection["work"]["kind"]
    root = collection.get("library_root")
    if root and Path(root).resolve() != Path(library_root_for(config, kind)).resolve():
        invalid("片单目录与当前媒体库不符，请从作品页重新选择")
    if kind == "movie":
        if [t["key"] for t in collection["targets"]] != ["movie"]:
            invalid("WEB 电影只支持一部正片")
        return
    seasons = {t.get("season") for t in collection["targets"]}
    if kind != "tv" or len(seasons) != 1 or not next(iter(seasons)):
        invalid("WEB 完结仅支持剧集库中的单季收藏，请从作品页选择一季")


def occupied(library, collection):
    """已入库或在途的目标集：{集号: 占用它的下载}，只靠媒体库里的文件占用时列表为空。

    按改过集号以后实际对应的集算，不按下载时的发布编号算（见 effective_keys）。
    """
    from . import service

    keys = {
        row["key"]: [] for row in collection["report"].get("rows", []) if row.get("published")
    }
    for row in service.list_transfers(library.folder, library.config(), collection["id"]):
        if row["link_role"] != "episode" or row["status"] == "rejected":
            continue
        for key in effective_keys(row, collection):
            if row["status"] != "retired" or key in keys:
                keys.setdefault(key, []).append(row)
    return keys


def _require_free(key, holders, hashes):
    """同一集已有别的下载或成品时，说清楚是谁占着、怎样才能再下。"""
    if holders is None or any(not set(hashes).isdisjoint(load(row["hashes"])) for row in holders):
        return  # 没人占用，或者就是同一个种子的重复提交。
    active = [row for row in holders if row["status"] != "retired"]
    if not active:
        message = f"{key} 已经在媒体库里，请重新选择缺集"
    else:
        row = active[0]
        released = load(row["link_target_keys"] or "[]")
        moved = f"，发布编号是 {'、'.join(released)}" if released != [key] else ""
        message = (
            f"{key} 已有下载任务「{row['title']}」（{TRANSFER_STATES.get(row['status'], '处理中')}{moved}）。"
            "它不是这一集时，先在片单里改正它的集号，否则等它入库，或移除这个下载"
        )
    raise TransferError("DUPLICATE", message, 409)


def _is_bd(title):
    return (
        classify(title) in ("bdrip", "disc", "remux")
        or classify_release_source(title) in ("bd", "disc")
        or re.search(r"(?i)(?<![a-z0-9])(?:BD|Blu[ .-]?Ray|Remux)(?![a-z])", title)
    )


def _movie_conflict(title, work):
    """WEB 单集常只写 [01]。有电影标记时可作章号，明确的 TV 季集号始终排除。"""
    text = plain_text(title)
    rest = CHAPTER.sub(" ", text)
    if seasons_in(rest) or season_pack.has_episodes(rest, allow_chapter_numbers=film_marked(text)):
        return "标注了剧集季号或集数"
    if other_chapter(work, text):
        return "电影章节不符"
    if bonus_material(title, None, work):
        return "预告或特典"
    return None


def analyze(item, collection, offset=0):
    """搜索预览和提交下载按同一规则核对电影或剧集。"""
    from ..tracking.rules import evaluate_item, is_batch_title

    title = item["title"]
    movie = collection["work"]["kind"] == "movie"
    # 同一种子合并后，WEB 标记可能只在另一站的标题里，明确冲突也不能被合并掉。
    titles = [title, *item.get("_titles", [])] if movie else [title]
    if item.get("type") in ("bdrip", "remux", "disc") or any(_is_bd(t) for t in titles):
        return {"skip_reason": "蓝光或原盘"}
    if movie:
        for name in titles:
            if reason := _movie_conflict(name, collection["work"]):
                return {"skip_reason": reason}
        if item.get("type") != "web" and not any(
            classify(t) == "web" or classify_release_source(t) == "web" for t in titles
        ):
            return {"skip_reason": "未识别到 WEB 片源标记"}
        return {"web_role": "pack", "type": "web"}
    season = collection["targets"][0]["season"]
    parts = collection.get("parts") or []
    pointed, named = named_part(title, parts, season)
    try:
        scope = season_pack.web_scope(collection, title, offset)
    except TransferError as exc:
        return {"skip_reason": exc.message}
    status, evidence = season_pack.title_evidence(title, scope)
    part = scope.get("pack_part")
    if is_batch_title(title) or status == "season":
        if status == "incompatible" or (pointed and not named and parts):
            return {"skip_reason": "未覆盖所选季"}
        result = {"web_role": "pack", "pack_status": status, "type": "web"}
        if part:
            result["pack_part"] = {k: part.get(k) for k in ("first", "last", "label")}
        return result
    decision = evaluate_item(item, {"episode_offset": offset}, collection)
    parsed = decision["parsed"]
    # 有些 WEB 整季包只写片名和压制参数。先排除单集、特典和集号冲突，
    # 再把没写集数的包交给下载时的文件清单核对。
    if (
        evidence == "vague"
        and not pointed
        and decision["verdict"] == "skipped_unparsed"
        and parsed["source_kind"] == "web"
        and not film_marked(title)
        and episode_evidence(title, work=collection["work"]).reason == "MAPPING_REQUIRED"
    ):
        return {"web_role": "pack", "pack_status": status, "type": "web"}
    if decision["verdict"] in ("submit", "skipped_out_of_scope", "skipped_before_start"):
        raw = parsed["raw_episode"]
        if named or parsed["season"] != season:
            part = named or next((p for p in parts if p.get("label") == parsed["season"]), None)
            delta = part_offset([raw], part) if part else None
            if delta is None:
                return {"skip_reason": "季号或分段集号不符"}
            key = next(
                (t["key"] for t in collection["targets"] if t["episode"] == raw + delta), None
            )
            return {
                "web_role": "episode",
                "type": "web",
                "raw_episode": raw,
                "fixed_offset": delta,
                "revision": parsed["revision"],
                "target_key": key,
            }
        if not pointed:
            return {
                "web_role": "episode",
                "type": "web",
                "raw_episode": parsed["raw_episode"],
                "revision": parsed["revision"],
                "target_key": parsed["target_key"] if decision["verdict"] == "submit" else None,
            }
    return {"skip_reason": "季号不符" if parsed["season"] is not None else decision["reason"]}


def preview(item, collection):
    """无季号的同长度分段，列出各个偏移能匹配到的范围供前端切换。"""
    from ..tracking.rules import is_batch_title

    result = analyze(item, collection)
    if not collection.get("parts") or not is_batch_title(item["title"]):
        return result
    options = []
    for part in collection["parts"]:
        alt = analyze(item, collection, part["first"] - 1)
        if alt.get("pack_part", {}).get("first") == part["first"]:
            options.append(alt["pack_part"])
    if len(options) > 1 or (options and "pack_part" not in result):
        result["pack_options"] = options
    return result


def _episode_offset(offset):
    if isinstance(offset, bool) or not isinstance(offset, int) or abs(offset) > 999:
        invalid("集号偏移须为 -999 到 999 之间的整数")
    return offset


def _options(body):
    assumption = body.get("subtitle_assumption", "hardsub_zh_hans")
    if assumption not in ("hardsub_zh_hans", "hardsub_zh_hant", "detect"):
        invalid("请选择简中硬字幕、繁中硬字幕或实际检测")
    offset = _episode_offset(body.get("episode_offset", 0))
    downloader = body.get("downloader", "qb")
    if downloader not in ("qb", "115"):
        invalid("请选择有效的下载器")
    return assumption, offset, downloader


def require_episode(collection, key):
    if collection["work"]["kind"] == "movie":
        invalid("WEB 电影不支持单集下载")
    if not isinstance(key, str) or not any(t["key"] == key for t in collection["targets"]):
        invalid("请指定所选季内的目标集")


def _episode(collection, key, offset):
    require_episode(collection, key)
    return {"role": "episode", "target_keys": [key], "episode_offset": offset}


def _choices(root, config, sid, owner, body):
    """只接受这次搜索的公开来源，忽略浏览器提供的标题、链接和版本号。"""
    picks = body.get("picks")
    if not isinstance(picks, list) or not 1 <= len(picks) <= len(owner["targets"]):
        invalid("请选择一个发行包或要下载的单集")
    with db(root, config["mode"]) as conn:
        rows = conn.execute(
            "SELECT items FROM results WHERE search_id=? ORDER BY source", (sid,)
        ).fetchall()
    lookup = {
        (item["id"], origin["id"]): (item, origin)
        for item in merge_items([i for row in rows for i in load(row["items"])])
        for origin in item["origins"]
        if origin["source"] in SOURCES
    }
    _, default_offset, downloader = _options(body)
    chosen = set()
    for pick in picks:
        if not isinstance(pick, dict):
            invalid("请选择有效的发布记录")
        release, origin = pick.get("release_id"), pick.get("origin_id")
        if (
            not isinstance(release, str)
            or not isinstance(origin, str)
            or (release, origin) not in lookup
        ):
            invalid("片源不属于本次搜索，请重新选择")
        item, source = lookup[release, origin]
        key = pick.get("target_key")
        offset = default_offset
        if pick.get("episode_offset") is not None:
            if key is None:
                invalid("只有单集可以单独指定集号偏移")
            offset = _episode_offset(pick["episode_offset"])
        match = analyze(item, owner, offset)
        payload = {
            "release_id": release,
            "origin_id": origin,
            "tier": "web",
            "downloader": downloader,
            "role": "pack",
        }
        if key is None:
            if len(picks) != 1 or match.get("web_role") != "pack":
                invalid(match.get("skip_reason") or "请选择一个匹配的 WEB 发行包")
            payload["episode_offset"] = offset
        else:
            payload.update(_episode(owner, key, match.get("fixed_offset", offset)))
            if key in chosen or match.get("target_key") != key:
                invalid("单集重复或集号不符，请核对目标集和偏移")
            chosen.add(key)
            payload["revision"] = match["revision"]
        payload["idempotency_key"] = f"web:{release}:{origin}:{key or 'pack'}:{downloader}"
        yield payload, (item, source)


def _submit(library, context, body, choices):
    from . import service, work_search

    root, config = library.folder, library.config()
    require_archive(context, config)
    assumption, offset, downloader = _options(body)
    if downloader == "115" and config["mode"] != "live":
        invalid("演示模式不连接 115")
    movie = context["work"]["kind"] == "movie"
    if movie and offset:
        invalid("WEB 电影不支持集号偏移")
    draft = not context.get("id") or context["id"].startswith("draft-")
    if draft:
        selected = work_search.with_policy(
            {k: v for k, v in context.items() if k not in ("id", "parts")}, body
        )
    # 完成所有联网、种子及集号检查后再创建片单。慢速种子站不占用下载器锁。
    prepared = []
    hashes = set()
    for payload, resolved in choices:
        data = service.prepare(root, config, context, payload, resolved=resolved)
        torrent, _, _, title, _ = data
        if movie:
            # 手动导入没有搜索标题。也要核对片源站返回的实际种子名称。
            if reason := _movie_conflict(torrent.name, context["work"]):
                invalid(reason)
            if torrent.raw and not any(
                not _is_bd(path) and not _movie_conflict(path, context["work"])
                for path in torrent.video_paths
            ):
                invalid("种子文件清单中没有可用的 WEB 电影正片")
        elif payload["role"] == "pack":
            context = season_pack.web_scope(context, title, payload["episode_offset"])
            if part := context.get("pack_part"):
                payload["episode_offset"] = part["first"] - 1
        if _is_bd(title) or _is_bd(torrent.name):
            invalid("蓝光或原盘请在 BD 收藏中下载")
        if not resolved and payload["role"] == "episode":
            from ..tracking.rules import is_batch_title

            if is_batch_title(title):
                invalid("单集导入不接受合集，请核对磁力或种子")
            parsed = analyze({"title": title}, context, payload["episode_offset"])
            if "fixed_offset" in parsed:
                payload["episode_offset"] = parsed["fixed_offset"]
            if (
                parsed.get("raw_episode") is not None
                and parsed["target_key"] != payload["target_keys"][0]
            ):
                invalid("单集标题与目标集不符，请核对集号偏移")
        if hashes.intersection(torrent.hashes):
            invalid("同一个种子不能用于多个单集")
        hashes.update(torrent.hashes)
        prepared.append((payload, data))
    if downloader == "qb":
        service.client_key(config)

    with service.submission_guard(library, config):
        if draft:
            collection = work_search.existing_order(library, selected) or library.create(**selected)
        else:
            collection = library.collection(context["id"])
            if collection["targets"] != context["targets"]:
                invalid("片单范围已变化，请重新搜索")
        require_archive(collection, library.config())
        hold = work_search.preview_hold(
            library, collection, {"policy": selected["policy"]} if draft else body
        )
        if prepared[0][0]["role"] == "episode":
            existing = occupied(library, collection)
            for payload, data in prepared:
                key = payload["target_keys"][0]
                _require_free(key, existing.get(key), data[0].hashes)
            # 同一批单集在一个下载库事务中登记。任何一集冲突都不会留下半批任务。
            with db(root, config["mode"]) as conn:
                conn.execute("BEGIN IMMEDIATE")
                tasks = [
                    service.submit(
                        root,
                        config,
                        collection,
                        payload,
                        search_scope=context,
                        prepared=data,
                        episode_batch=conn,
                        hold=hold,
                    )
                    for payload, data in prepared
                ]
                for task, (payload, _) in zip(tasks, prepared):
                    task["target_keys"] = payload["target_keys"]
        else:
            payload, data = prepared[0]
            tasks = [
                service.submit(
                    root, config, collection, payload, search_scope=context, prepared=data, hold=hold
                )
            ]
        cid = collection["id"]
        library.set_web_subtitles(cid, assumption)
        library.wake(cid)
    return {"collection_id": cid, "transfers": tasks, "entry": work_search.entry(library, cid)}


def download(library, sid, context, body):
    require_archive(context, library.config())
    choices = list(_choices(library.folder, library.config(), sid, context, body))
    return _submit(library, context, body, choices)


def import_manual(library, context, body):
    _, offset, downloader = _options(body)
    payload = {k: body[k] for k in ("magnet", "torrent_base64") if body.get(k)}
    payload.update(
        tier="web",
        role="pack",
        episode_offset=offset,
        downloader=downloader,
        public_confirmed=body.get("public_confirmed") is True,
    )
    if body.get("role", "pack") == "episode":
        keys = body.get("target_keys")
        if not isinstance(keys, list) or len(keys) != 1:
            invalid("单集下载请指定一个目标集")
        payload.update(_episode(context, keys[0], offset))
    elif body.get("role", "pack") != "pack":
        invalid("请选择发行包或单集")
    payload["idempotency_key"] = "web-import:" + digest(dumps(payload))
    result = _submit(library, context, body, [(payload, None)])
    return {
        "collection_id": result["collection_id"],
        "transfer": result["transfers"][0],
        "entry": result["entry"],
    }
