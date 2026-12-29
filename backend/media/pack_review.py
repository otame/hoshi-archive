"""Preview a package outside the live candidate pool and commit one reviewed season."""

import hashlib
import json
import logging
import re
import subprocess
import unicodedata
from collections import defaultdict
from pathlib import Path, PurePosixPath

from fastapi import HTTPException

from ..bd_structure import fold_title, titles_of
from ..logging_setup import log_swallowed
from ..orders import follows_broadcast
from ..release_groups import credited_groups
from ..release_titles import MOVIE, names_work, release_revision, year_conflict_detail
from ..schemas.errors import inactive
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
from .release_assets import same_video_name, written_suffix
from .season_subtitles import numbered_member, pack_script, paired_number
from .subtitles import (
    TEXT,
    cautions,
    clock,
    coverage,
    coverage_text,
    database,
    opening_lines,
    pool,
    purpose,
    settled_languages,
)

log = logging.getLogger(__name__)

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


#: 只由目录或包名里的季号得出的疑问：和库里的成品同名时，以同名为准。
_SEASON_REASONS = (
    "包名、目录与文件的季号不一致", "包含多个季度，文件未标明所属季", "该文件的季号不属于当前片单"
)


def _original_names(rows):
    """成品入库前的文件名：``[(集, 去掉「S00E01-」前缀的文件名)]``。"""
    return [
        (key, Path(re.sub(r"^S\d+E\d+(?:-E?\d+)?\s*-\s*", "", Path(raw).name, flags=re.I)))
        for key, row in rows.items()
        if row.get("published") and (raw := row.get("destination"))
    ]


def _same_release_key(item, originals):
    """和这份字幕同名的成品是哪一集；没有或不止一集时为 None。"""
    name = PurePosixPath(str(item["label"]).replace("\\", "/")).name
    # 「01.chs.ass」这样只有编号的名字，哪部作品都对得上，不能当依据。
    if len(re.findall(r"[^\W\d_]", re.sub(r"\.[^.]*$|\[[^\]]*\]", "", name))) < 4:
        return None
    found = {key for key, video in originals if same_video_name(name, video)}
    return found.pop() if len(found) == 1 else None


def _prefer_same_name(item, key, row):
    """同名的成品比目录里的季号可信：特典常按原来的季分目录，TMDB 却都放在第 0 季。"""
    item["hint"] = key
    if item["review_reason"] in _SEASON_REASONS:
        seasons = "、".join(
            f"第 {s} 季"
            for s in sorted(set().union(*(
                seasons_in(part) for part in PurePosixPath(item["label"].replace("\\", "/")).parts
            )))
        )
        item["review_reason"] = ""
        item["match_note"] = f"和媒体库里 {key} 的原文件同名" + (
            f"；目录写的是{seasons}，以同名文件为准" if seasons else ""
        )
    try:
        duration = float(row.get("duration_seconds") or 0)
    except (TypeError, ValueError):
        return
    if duration and item.get("end", 0) < 0.5 * duration and not item["review_reason"]:
        item["review_reason"] = (
            f"和 {key} 的原文件同名，但字幕到 {clock(item['end'])} 就结束了，片长 {clock(duration)}"
        )


#: 目录名里不算作品名的说法：语言、格式、画质、碟片和特典分类。
_PLAIN_FOLDER = re.compile(
    r"(?<![a-z0-9])(?:tv|movies?|bd|dvd|web|(?:bd|dvd|web)-?(?:rip|box|subs?)|sps?|ova|oad|ona|specials?|extras?|bonus|menu|nc(?:op|ed)|"
    r"op|ed|pv|cm|subs?|subtitles?|fonts?|ass|ssa|srt|sup|vtt|chs|cht|sc|tc|gb|big5|jpn?|chi|eng?|zh|han[st]|"
    r"s(?:eason)?[ ._-]*\d+|vol(?:ume)?[ ._-]*\d+|dis[ck][ ._-]*\d*|\d+(?:[pi]|bit)?|\d+x\d+|[xh]\.?26[45]|hevc|avc|flac|aac)"
    r"(?![a-z0-9])|[简簡繁]?[体體]?[中日双雙]?[语語]?字幕[包组組]?|[简簡繁][体體中日]?|[中日双雙][语語字]|"
    r"特[典别別][篇编]?|番外[篇编]?|小[剧劇][场場]|正[片篇]|[剧劇][场場]版|第\s*\w{1,3}\s*[季期卷碟]|字[体體]",
    re.I,
)
#: 「超时空要塞 7」：名字后面只多一个序号，说的是续作。
_SEQUEL_TAIL = re.compile(r"(?<=[^\W\d_])[\W_]*(?:[2-9]|[1-9]\d|II|III|IV|VI{0,3}|IX|X)$", re.I)


def _lead(stem):
    """文件名开头括号里的发布组。"""
    found = re.match(r"\s*[\[【]([^\]】]+)[\]】]", unicodedata.normalize("NFKC", stem))
    return fold_title(found[1]) if found else None


def _titled(part, group=None):
    """目录名或文件名里像作品名的那一段；只有语言、画质、分类和组名时为空。括号外的优先。"""
    part = unicodedata.normalize("NFKC", part)
    inside = re.findall(r"[\[【(]([^\[\]【】()]*)[\]】)]", part)
    outside = re.split(r"[\[【(][^\[\]【】()]*[\]】)]", part)
    for piece in (*outside, *inside):
        if fold_title(piece) != group and len(
            re.findall(r"[^\W\d_]", _PLAIN_FOLDER.sub(" ", piece))
        ) >= 2:
            return piece.replace("_", " ").strip(" -.[]")
    return ""


def _folder_work(folder, work, group=None):
    """这个目录说的是不是片单的作品：``(是, 目录里写的作品名)``；看不出来时为 ``(None, "")``。"""
    for part in reversed(PurePosixPath(folder).parts):
        title = _titled(part, group)
        if names_work(part, work):
            return True, title or part
        if title:
            return False, title
    return None, ""


def _other_works(items, collection, arcs):
    """系列包里不属于片单作品的那些：``{字幕: 目录里写的作品名}``。

    只在包里有目录或文件明确写着片单的作品，另一个目录和里面的文件都写着别的名字，
    而且按编号会和片单抢集号时才算。片名带篇章的多季作品由 arc_mapping 处理。
    """
    targets = collection.get("targets") or ()
    work = collection.get("work") or {}
    if work.get("kind") != "tv" or {t.get("season") for t in targets} != {1}:
        return {}
    folders = defaultdict(list)
    for item in items:
        label = unicodedata.normalize("NFKC", item["label"]).replace("\\", "/")
        path = PurePosixPath(label)
        folders[path.parent.as_posix()].append((item, path.stem))
    if len(folders) < 2:
        return {}
    own, exact, others, titles = set(), False, {}, {}
    for folder, members in folders.items():
        leads = {_lead(stem) for _, stem in members}
        same, title = titles[folder] = _folder_work(folder, work, leads.pop() if len(leads) == 1 else None)
        if same or any(names_work(stem, work) for _, stem in members):
            own.add(folder)
            exact |= not _SEQUEL_TAIL.search(title)
        elif title and all(_titled(stem, _lead(stem)) for _, stem in members):
            others[folder] = title
    if exact:
        # 有一个目录正好是这部作品，「作品名 7」就是另一部，不是第 7 季。
        for folder in list(own):
            _, title = titles[folder]
            if _SEQUEL_TAIL.search(title) and not any(
                fold_title(title) == fold_title(name) for name in titles_of(work)
            ):
                own.discard(folder)
                others[folder] = title
    if not own or not others:
        return {}

    def numbers(folder):
        return {n for item, _ in folders[folder] if (n := numbered_member(item["label"])) is not None}

    known = {t.get("episode") for t in targets}
    inside = set().union(*map(numbers, own))
    outside = set().union(*map(numbers, others))
    if not (inside & outside or outside - known or not inside):
        return {}  # 集号接着往下排，可能是同一部作品分目录放。
    return {
        item["id"]: title
        for folder, title in others.items() for item, _ in folders[folder]
        if not (arcs.get(item["id"]) or ("",))[0]
    }


def _ova_series(items, archive, collection):
    """片单的作品本身就是一套 OVA：文件写 OVA 01–04，正好是片单的全部几集。

    正片旁边附送的 OVA 数量对不上整季，或者同一个包里另有普通集号，仍按特典处理。
    """
    targets = collection.get("targets") or ()
    work = collection.get("work") or {}
    seasons = {t.get("season") for t in targets}
    if work.get("kind") != "tv" or len(seasons) != 1 or 0 in seasons or len(targets) < 2:
        return {}
    keys = {t.get("episode"): t["key"] for t in targets}
    found, numbers = {}, set()
    for item in items:
        label = unicodedata.normalize("NFKC", item["label"]).replace("\\", "/")
        leaf = PurePosixPath(label).name
        if numbered_member(leaf) is not None or infer_keys(leaf)[0]:
            return {}
        named = {int(n) for n in _OVA_NUMBER.findall(leaf)}
        if len(named) == 1 and (
            names_work(PurePosixPath(leaf).stem, work) or _folder_work(PurePosixPath(label).parent, work)[0]
            or names_work(archive, work)
        ):
            numbers |= named
            found[item["id"]] = keys.get(named.pop())
    return found if numbers == set(keys) else {}


_OVA_NUMBER = re.compile(r"(?<![a-z])(?:OVA|OAD)[\s._\[\](-]*0*(\d{1,2})(?!\d)", re.I)


def _shifted_specials(items, archive, rows, targets):
    """后几季的 SP 各自从 01 编号，集表却把各季的特别篇接着往下排（第二季 SP01 是 S00E09）。

    同一组字幕挪过去以后，每集片长都比最后一句对白多出几乎一样的时间，而且只有一处
    这样，才给出集号。发行顺序仍可能和集表不同，所以留给用户核对。
    """
    order = sorted((t["episode"], key) for key, t in targets.items() if t.get("season") == 0)
    lengths = {}
    for episode, key in order:
        try:
            lengths[episode] = float((rows.get(key) or {}).get("duration_seconds") or 0)
        except (TypeError, ValueError):
            continue
    runs = defaultdict(dict)
    for item in items:
        leaf = PurePosixPath(unicodedata.normalize("NFKC", item["label"]).replace("\\", "/")).name
        numbers = {int(n) for n in _SPECIAL_NUMBER.findall(leaf)}
        if len(numbers) != 1 or item["hint"] or item.get("same_name") or infer_keys(item["label"])[0]:
            continue
        run = runs[item.get("folder") or "", item["language"]]
        # 同一编号有两份时分不清哪份是哪份，整组不推算。
        n = numbers.pop()
        run[n] = None if n in run else item
    for run in runs.values():
        whole = None not in run.values()
        seasons = set().union(*(
            seasons_in(unicodedata.normalize("NFKC", text))
            for text in (archive, *(i["label"] for i in run.values() if i))
        ))
        fits = []
        for shift in range(-min(run) + 1, max(lengths, default=0)) if whole and len(run) >= 3 else ():
            gaps = [
                lengths.get(n + shift, 0) - item["end"] if lengths.get(n + shift) else None
                for n, item in run.items()
            ]
            if None not in gaps and min(gaps) > -3 and max(gaps) - min(gaps) <= 5 and all(
                item["end"] >= 0.5 * lengths[n + shift] for n, item in run.items()
            ):
                fits.append((shift, sum(gaps) / len(gaps)))
        season = seasons.pop() if len(seasons) == 1 else None
        for n, item in run.items():
            if not item or item["review_reason"] not in ("", *_SEASON_REASONS):
                continue
            named = f"第 {season} 季的 SP{n:02d}" if season else f"SP{n:02d}"
            if len(fits) == 1 and fits[0][0]:
                shift, gap = fits[0]
                key = f"S00E{n + shift:02d}"
                item.update(hint=key, review_reason=(
                    f"{named} 按片长对应 {key}：这一组往{'后' if shift > 0 else '前'}挪 {abs(shift)} 集，"
                    f"每集片长都比最后一句对白多约 {gap:.0f} 秒。请核对内容后选用"
                ))
            elif season and season > 1:
                item["review_reason"] = (
                    f"{named}：集表把各季的特别篇接在一起编号，不一定是 S00E{n:02d}，请核对内容后指定"
                )


def _drop_regular_numbers(items, rows):
    """特别篇片单里，只凭编号对上、片长却装不下的字幕多半是正篇：不给出集号，说明依据。"""
    numbered = [
        i for i in items
        if i["hint"] and not i.get("same_name") and not i["bonus"] and not infer_keys(i["label"])[0]
    ]
    measured = [i for i in numbered if (rows.get(i["hint"]) or {}).get("duration_seconds")]
    long = {i["id"]: _coverage(i, rows[i["hint"]]) for i in measured if _too_long(i, rows[i["hint"]])}
    whole = 2 * len(long) > len(measured)
    for item in numbered:
        if found := long.get(item["id"]):
            reason = f"编号对应 {item['hint']}，片长却不符（{found['text']}），像是正篇的字幕"
        elif whole:
            reason = "同一个包里按编号对上的特别篇片长都不符，像是正篇的字幕"
        else:
            continue
        item.update(hint=None, review_reason=item["review_reason"] or reason)


#: 名称自己写明是特别篇的说法。
_SPECIAL_MARK = re.compile(
    r"(?<![a-z])(?:sps?|ova|oad|ona|specials?|s0{1,2}(?:e\d+)?|mini|picture[ ._-]*drama)(?![a-z])"
    r"|特[别別典]|番外|[朗郎][读讀読]|迷你|短篇|[总總]集|回[顾顧]|剧场|劇場",
    re.I,
)


_SPECIAL_NUMBER = re.compile(
    r"(?<![a-z])(?:sp|ova|oad|specials?|番外篇?|特[别別]篇)[\s._\[\](（-]*0*(\d{1,2})(?!\d)", re.I
)


def _doubt_plain_numbers(items, archive, arcs, rows, targets):
    """特别篇和正篇各有一套编号：没写明是特别篇、只对上编号的字幕不预选，留给用户核对。
    包名写了 SP、OVA 也只在整个包都是特别篇、这一集又有片长可核对时算数。写明 OVA 02 的给出
    集号提示，但发行的编号和集表的特别篇编号不一定是同一套，也不预选。"""
    pack = unicodedata.normalize("NFKC", archive)
    whole = _SPECIAL_MARK.search(pack) and not re.search(
        r"[+&]|含|附[带帶]|(?<![a-z])tv(?![a-z])|全集|合集|正篇|s0?[1-9]", pack, re.I
    )
    for item in items:
        if not item["hint"] and not item["review_reason"] and not item["bonus"]:
            leaf = PurePosixPath(unicodedata.normalize("NFKC", item["label"]).replace("\\", "/")).name
            numbers = {int(n) for n in _SPECIAL_NUMBER.findall(leaf)}
            key = f"S00E{numbers.pop():02d}" if len(numbers) == 1 else None
            if key in targets:
                item.update(
                    hint=key,
                    review_reason=f"按特别篇的编号对应 {key}，发行和集表的编号不一定相同，请核对内容",
                )
            continue
        measured = (rows.get(item["hint"]) or {}).get("duration_seconds")
        if (
            whole and measured
            or not item["hint"] or item["review_reason"] or item.get("same_name")
            or item.get("key") or item["id"] in arcs or infer_keys(item["label"])[0]
            or _SPECIAL_MARK.search(unicodedata.normalize("NFKC", item["label"]))
        ):
            continue
        item["review_reason"] = (
            f"只有编号对得上 {item['hint']}，这一集还没有片长可以核对，请核对后再选用"
            if whole else
            f"只有编号对得上 {item['hint']}，没有写明是特别篇，可能是同号的正篇，请核对后再选用"
        )


def _follow_existing(items, existing):
    """包里有一份和某个特别篇现有的字幕完全相同：它就是这一集的，文件名里的编号说的是别的
    编号法。同一集里别的字幕只是编号碰巧相同，不预选。"""
    owners = defaultdict(set)
    for key, files in existing.items():
        for file in files if key.startswith("S00E") else ():
            if file["content_key"]:
                continue
            for ident in file["same"]:
                owners[ident].add(key)
    by_id = {item["id"]: item for item in items}
    for ident, keys in owners.items():
        item = by_id[ident]
        if len(keys) != 1 or item["hint"] in keys or infer_keys(item["label"])[0]:
            continue
        [key] = keys
        for other in items:
            if other["hint"] == key and not other["review_reason"] and other["id"] not in owners:
                other["review_reason"] = (
                    f"{key} 现有的字幕和包里「{PurePosixPath(item['label']).name}」完全相同，"
                    "这一份只是编号相同，请核对"
                )
        item.update(hint=key, match_note=f"内容和媒体库里 {key} 现有的字幕完全相同")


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


_REISSUE_YEAR_RE = re.compile(
    r"(?:bd[- .]?(?:rip|box|remux)|blu[- .]?ray|remaster|reissue|box|dvd|再版|重制|复刻|发售)",
    re.I,
)
_LANG_LABEL = {
    "zh-Hans": "简体中文",
    "zh-Hant": "繁体中文",
    "zh": "中文",
    "und": "未知语言",
}


def _pack_version_conflict(library, archive, items, collection):
    """检查整包是否存在年份或总集数明显冲突（如 2019 重制版 18 集 vs 2000 原版 12 集）。

    区分作品/重制版年份与仅标蓝光再版年份（如 2019 BDRip）：前者阻止自动预选并列出已有同名
    不同年份条目对照；后者仅作提示并保留手动复核选用入口。
    """
    work = collection.get("work") or {}
    targets = collection.get("targets") or []
    wanted_seasons = {t.get("season") for t in targets}
    single_regular = work.get("kind") == "tv" and len(wanted_seasons) == 1 and 0 not in wanted_seasons

    conflict_years: set[int] = set()
    reissue_only_years: set[int] = set()
    target_years: set[int] = set()
    non_bonus_items = [i for i in items if not _is_bonus(i["label"], collection)]
    sample_texts = [
        archive,
        *(dict.fromkeys(i.get("attribution") or "" for i in non_bonus_items if i.get("attribution"))),
        *(i["label"] for i in non_bonus_items),
    ]
    for text in sample_texts:
        conflict, found_y, aired_y = year_conflict_detail(text, collection)
        target_years |= aired_y
        if not conflict:
            continue
        if _REISSUE_YEAR_RE.search(text):
            reissue_only_years |= found_y
        else:
            conflict_years |= found_y

    # 统计未带其他季号标记的正篇集号分布，判断是否存在总集数超出（例如 18 集包对 12 集老版）。
    pack_regular_nums: set[int] = set()
    target_nums = {int(t["episode"]) for t in targets if isinstance(t.get("episode"), int)}
    if single_regular and target_nums:
        only_season = next(iter(wanted_seasons))
        for i in non_bonus_items:
            member_seasons = seasons_in(i["label"])
            if member_seasons and member_seasons != {only_season}:
                continue
            named, _ = infer_keys(i["label"])
            if len(named) == 1:
                m = re.fullmatch(r"S(\d+)E(\d+)", named[0])
                if m and int(m[1]) == only_season:
                    pack_regular_nums.add(int(m[2]))
            else:
                num = numbered_member(i["label"])
                if num is not None:
                    pack_regular_nums.add(int(num))

    count_overshoot = bool(
        single_regular
        and target_nums
        and len(pack_regular_nums) > len(target_nums)
        and max(pack_regular_nums) > max(target_nums)
    )
    has_hard_year = bool(conflict_years)
    reissue_only = bool(reissue_only_years) and not has_hard_year and not count_overshoot

    if not has_hard_year and not count_overshoot and not reissue_only:
        return None

    # 查找片库中已存在的同名不同年份条目（例如 2019 版 84163），便于并列对照首播年、首集标题和集数。
    own_names = {fold_title(n) for n in titles_of(work) if n and len(fold_title(n)) >= 2}
    competing = []
    try:
        rows = library.store.all(
            "SELECT id, work, targets FROM collections WHERE id<>? AND state NOT IN ('deleting','deleted')",
            (collection["id"],),
        )
    except Exception:
        log_swallowed(log, "读取同名片单失败，不列出可对照的条目")
        rows = []
    seen_works: set[tuple[str, str]] = set()
    for row in rows:
        try:
            ow = json.loads(row["work"])
            ot = json.loads(row["targets"])
        except Exception:
            continue
        if ow.get("kind") != work.get("kind"):
            continue
        oid = (str(ow.get("provider") or ""), str(ow.get("source_id") or ""))
        if oid == (str(work.get("provider") or ""), str(work.get("source_id") or "")) or oid in seen_works:
            continue
        other_names = {fold_title(n) for n in titles_of(ow) if n and len(fold_title(n)) >= 2}
        if not (own_names & other_names or any(a in b or b in a for a in own_names for b in other_names)):
            continue
        oyear = ow.get("year")
        if oyear and (not target_years or int(str(oyear)[:4]) not in target_years):
            seen_works.add(oid)
            competing.append(
                {
                    "collection_id": row["id"],
                    "provider": ow.get("provider") or "",
                    "source_id": str(ow.get("source_id") or ""),
                    "title": str(ow.get("title") or ""),
                    "year": oyear,
                    "episode_count": len(ot),
                    "first_episode_title": str(ot[0].get("title") or "") if ot else "",
                }
            )

    all_pack_years = sorted(conflict_years or reissue_only_years)
    sorted_target_years = sorted(target_years)
    first_ep_title = str(targets[0].get("title") or "") if targets else ""
    current_work = {
        "provider": work.get("provider") or "",
        "source_id": str(work.get("source_id") or ""),
        "title": str(work.get("title") or ""),
        "year": sorted_target_years[0] if sorted_target_years else work.get("year"),
        "episode_count": len(targets),
        "first_episode_title": first_ep_title,
    }

    if reissue_only:
        y_txt = "、".join(map(str, all_pack_years))
        t_txt = "、".join(map(str, sorted_target_years)) or "未知"
        msg = (
            f"包名或文件名包含疑似再版/BD 发行年份（{y_txt}），与作品首播年（{t_txt}）不同；"
            "请核对片名、集名与对白后选用"
        )
        kind = "reissue_year"
    else:
        parts = []
        if has_hard_year:
            parts.append(
                f"字幕标注年份 {'、'.join(map(str, sorted(conflict_years)))} 与当前作品首播年 {'、'.join(map(str, sorted_target_years))} 不符"
            )
        if count_overshoot:
            parts.append(
                f"包内正篇共 {len(pack_regular_nums)} 集（至第 {max(pack_regular_nums)} 集），超出当前片单的 {len(target_nums)} 集"
            )
        msg = "整包疑似属于其他版本：" + "，".join(parts) + "。未核实作品归属前不自动预选"
        kind = "version_conflict" if (has_hard_year and count_overshoot) else (
            "year_mismatch" if has_hard_year else "episode_count_mismatch"
        )

    return {
        "kind": kind,
        "blocking": not reissue_only,
        "reissue_year_only": reissue_only,
        "message": msg,
        "pack_years": all_pack_years,
        "target_years": sorted_target_years,
        "pack_episode_count": len(pack_regular_nums) or None,
        "target_episode_count": len(targets),
        "current_work": current_work,
        "competing_works": competing,
    }


def _enrich_item_meta(item, work):
    rel = str(item.get("label") or "").replace("\\", "/")
    if "folder" not in item:
        parent = PurePosixPath(rel).parent.as_posix()
        if parent not in ("", "."):
            item["folder"] = parent
    if "group" not in item:
        groups = credited_groups(rel)
        if groups:
            item["group"] = groups[0]
    if "revision" not in item:
        if rev := release_revision(PurePosixPath(rel).name, work):
            item["revision"] = rev


def _build_groups(items, collection, current_rows, decisions):
    """按子目录、发布组、版式分辨率与语言对候选分组，供整批预选与缺集/版本冲突提示。"""
    target_keys = [t["key"] for t in collection.get("targets") or ()]
    target_set = set(target_keys)
    buckets: dict[tuple[str, str, str, str], list[dict]] = defaultdict(list)
    for item in items:
        if item.get("unavailable") or item.get("bonus"):
            continue
        if not item.get("hint") or item["hint"] not in target_set:
            continue
        bkey = (
            str(item.get("folder") or ""),
            str(item.get("group") or ""),
            str(item.get("layout") or ""),
            str(item.get("language") or "und"),
        )
        buckets[bkey].append(item)

    groups = []
    for (folder, group_name, layout, lang), members in buckets.items():
        by_key: dict[str, list[dict]] = defaultdict(list)
        for m in members:
            by_key[m["hint"]].append(m)
        covered_keys = [k for k in target_keys if k in by_key]
        missing_keys = [k for k in target_keys if k not in by_key]
        duplicate_keys: dict[str, list[str]] = {}
        assignments: dict[str, str] = {}
        overrun_keys: list[str] = []
        left_out: list[str] = []
        for k in covered_keys:
            entries = by_key[k]
            # 同名分段的 01、02 里只有一份装得进片长时，另一份不算同一集的另一个版本。
            fitting = [e for e in entries if _state(e, current_rows.get(k, {})) not in {"body", "review"}]
            if fitting and len(fitting) < len(entries):
                left_out.append(k)
                entries = fitting
            unique_hashes = {e["sha256"] for e in entries}
            if len(unique_hashes) > 1:
                duplicate_keys[k] = [e["id"] for e in entries]
                continue
            chosen = entries[0]
            if not decisions.get(k):
                assignments[k] = chosen["id"]
            st = _state(chosen, current_rows.get(k, {}))
            if st in {"body", "review"}:
                overrun_keys.append(k)
        parts = [p for p in (folder or "根目录", group_name, layout, _LANG_LABEL.get(lang, lang)) if p]
        conflicts = []
        if missing_keys:
            conflicts.append(f"缺 {len(missing_keys)} 集（{'、'.join(missing_keys[:5])}{'…' if len(missing_keys) > 5 else ''}），不跨目录填补")
        if duplicate_keys:
            conflicts.append(f"{len(duplicate_keys)} 集存在同号多版本/修订冲突（{'、'.join(list(duplicate_keys)[:5])}）")
        if left_out:
            conflicts.append(f"{len(left_out)} 集另有对白超出片长的字幕，已排除（{'、'.join(left_out[:5])}）")
        if overrun_keys:
            conflicts.append(f"{len(overrun_keys)} 集存在时长或对白异常，请确认前核对")
        groups.append(
            {
                "id": token(["pack-group", folder, group_name, layout, lang])[:16],
                "folder": folder,
                "group": group_name,
                "layout": layout,
                "language": lang,
                "label": " · ".join(parts),
                "item_ids": [m["id"] for m in members],
                "covered_keys": covered_keys,
                "covered_count": len(covered_keys),
                "total_targets": len(target_keys),
                "missing_keys": missing_keys,
                "duplicate_keys": duplicate_keys,
                "assignments": assignments,
                "overrun_keys": overrun_keys,
                "conflicts": conflicts,
            }
        )
    groups.sort(
        key=lambda g: (
            -g["covered_count"],
            len(g["duplicate_keys"]),
            {"zh-Hans": 0, "zh": 1, "zh-Hant": 2}.get(g["language"], 3),
            g["folder"],
            g["layout"],
        )
    )
    return groups


def make_draft(library, collection, name, result):
    items = []
    grouped = defaultdict(list)
    arc_hints = map_subtitle_pack(result["items"], collection)
    targets_by_key = {t["key"]: t for t in collection.get("targets") or ()}
    wanted_seasons = {t.get("season") for t in collection.get("targets") or ()}
    others = _other_works(result["items"], collection, arc_hints)
    # 系列包里其他作品的目录不参与判断：集数、年份和特典都只看写着这部作品的那些文件。
    ours = [i for i in result["items"] if i["id"] not in others]
    own_bonus = _own_bonus(ours, collection)
    ova = _ova_series(ours, name, collection)
    pack_conflict = _pack_version_conflict(
        library, name, [i for i in ours if i["id"] not in ova], collection
    )
    settled = settled_languages(pool(library.folder, collection), collection["decisions"])
    strict = (collection.get("policy") or {}).get("strict_simplified")
    known = None
    current_rows = {r["key"]: r for r in collection["report"].get("rows", [])}
    originals = _original_names(current_rows)
    for original in result["items"]:
        item = dict(original)
        _enrich_item_meta(item, collection.get("work"))
        if purpose(name, titles_of(collection.get("work"))) == "partial":
            item["purpose"] = "partial"
        script = item.get("package_script") or pack_script(name)
        if item["language"] in ("und", "zh") and script in ("zh-Hans", "zh-Hant"):
            item.update(language=script, language_source="package")
        if item["language"] in ("und", "zh") and item.get("sha256") in settled:
            item.update(language=settled[item["sha256"]], language_source="inherited")
        if other := others.get(item["id"]):
            item.update(
                hint=None, bonus=False, other_work=other, unavailable=_disallowed(item, collection.get("policy") or {}),
                needs_language=False, review_reason=f"目录写的是「{other}」，不是当前片单的作品",
            )
            items.append(item)
            continue
        item["hint"] = _episode_hint(item, collection)
        item["bonus"] = _is_bonus(item["label"], collection)
        item["review_reason"] = _review_reason(name, item["label"], collection, own_bonus)
        if key := ova.get(item["id"]):
            item.update(
                hint=key, bonus=False, review_reason="",
                match_note=f"这部作品就是 {len(targets_by_key)} 集 OVA，按 OVA 编号对应 {key}",
            )
        elif (
            not item["hint"] and not item["review_reason"] and wanted_seasons != {0}
            and (collection.get("work") or {}).get("kind") == "tv"
            and MOVIE.search(PurePosixPath(item["label"].replace("\\", "/")).name)
        ):
            item.update(film=True, review_reason="文件写的是剧场版，不对应单集")
        if pack_conflict and pack_conflict.get("blocking") and not item["bonus"]:
            item["version_conflict"] = True
            if not item["review_reason"]:
                item["review_reason"] = pack_conflict["message"]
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
        elif not item["hint"] and not item["review_reason"] and (
            infer_keys(item["label"])[1] == "MAPPING_CONFLICT"
        ):
            item["review_reason"] = "文件名里的几个集号互相矛盾，请核对后手动指定"
        if same := _same_release_key(item, originals):
            item["same_name"] = True
            _prefer_same_name(item, same, current_rows[same])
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
    if wanted_seasons == {0}:
        _drop_regular_numbers(items, current_rows)
        _shifted_specials(items, name, current_rows, targets_by_key)
        _doubt_plain_numbers(items, name, arc_hints, current_rows, targets_by_key)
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

    def usable(item):
        return item["hint"] and not item["unavailable"] and not item["review_reason"]

    episodes = by_episode(items) if len({i["hint"] for i in items if usable(i)}) > 1 else {}
    with database(library.folder) as db:
        existing = {
            key: _existing_files(db, items, row, episodes) for key, row in current_rows.items()
        }
    _follow_existing(items, existing)
    for item in items:
        if usable(item):
            grouped[item["hint"]].append(item)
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
            if not (pack_conflict and pack_conflict.get("blocking"))
            and not decisions.get(key)
            and len({i["sha256"] for i in candidates}) == 1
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
    groups = _build_groups(items, collection, current_rows, decisions)
    draft = {
        "id": token(
            [collection["id"], name, [(i["id"], i["hint"]) for i in items], decisions]
        )[:32],
        "name": name,
        "items": items,
        "rows": rows,
        "groups": groups,
        **({"pack_conflict": pack_conflict} if pack_conflict else {}),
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
                "cautions": cautions(item),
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
                    "match_note",
                    "unavailable",
                    "other_work",
                    "film",
                    "folder",
                    "group",
                    "layout",
                    "revision",
                    "version_conflict",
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


def opening(library, cid, key, item_id, source=None):
    """The first lines of the episode as it is now and of one candidate, side by side."""
    c = library.collection(cid)
    draft = latest(library.folder, cid)
    item = next((i for i in (draft or {}).get("items", ()) if i["id"] == item_id), None)
    row = next((r for r in c["report"].get("rows", []) if r["key"] == key), None)
    if not item or key not in {t["key"] for t in c["targets"]}:
        raise HTTPException(404, "预览已更换，请重新打开当前匹配结果")
    config = library._config_for(c)
    current = {"label": "", "lines": [], "message": "这一集现在没有能读出对白的字幕"}
    choices = _current_dialogue(row or {})
    # 没有指定时依次读，读出对白为止；用户指定了哪一份就只读那一份。
    for ident, label, path, track in choices:
        if source and ident != source:
            continue
        try:
            lines = opening_lines(path, config, track)
        except (MediaError, OSError, ValueError, subprocess.SubprocessError):
            continue
        if lines:
            current = {"id": ident, "label": label, "lines": lines, "message": ""}
            break
    try:
        lines = opening_lines(item["path"], config)
    except (MediaError, OSError):
        lines = []
    return {
        "key": key,
        "current": current,
        "choices": [{"id": ident, "label": label} for ident, label, _, _ in choices],
        "candidate": {
            "label": item["label"],
            "lines": lines,
            "message": "" if lines else "这份字幕读不出对白",
        },
    }


def _current_dialogue(row):
    """Where the dialogue of an episode can be read now: ``[(id, label, path, track)]``. Full
    dialogue goes first; signs, songs and forced tracks only when there is nothing else."""
    video = next(
        (p for k in ("destination", "source") if (p := row.get(k)) and Path(p).is_file()), None
    )
    if not video:
        return []
    order = {"dialogue": 0, "partial": 2}
    found = [
        (order.get(purpose(path.name), 1), path.name, path.name, path, None) for path in beside(video)
    ]
    for option in row.get("candidates") or ():
        if option.get("source") == "embedded" and not option.get("bitmap"):
            track = option["id"].removeprefix("track:")
            kind = "partial" if purpose(option["label"]) == "partial" else option.get("purpose")
            label = f"内封轨 {track} {option['label']}".rstrip()
            found.append((order.get(kind, 1), option["id"], label, video, track))
    return [entry[1:] for entry in sorted(found, key=lambda e: e[0])]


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
            raise inactive()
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
