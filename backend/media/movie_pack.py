"""One movie out of a download that also holds its bonus reels, or a second movie.

A movie collection has a single target, so everything else in the pack has to be told
apart from it: reels whose names do not say so, and another film ("前編" beside "後編")
with reels of its own, which belongs to that film's collection.
"""

import re
import unicodedata
from collections import defaultdict
from pathlib import Path, PurePosixPath
from typing import NamedTuple

from ..bd_structure import episode_evidence
from ..release_titles import film_marked
from .core import classify_in, confirmed_key, film_matches, source_keys

# A reel is far smaller than the film it comes with; a second film is not.
REEL_SHARE = 4


class Sorted(NamedTuple):
    assets: list
    # asset_id -> "extra" or "film" (another film, still without a collection).
    roles: dict


def asset_id(asset):
    relative = str(asset.get("relative") or Path(asset["path"]).name)
    return f"{asset.get('transfer_id', '')}:{relative}", relative


def decided(decisions, ident, relative):
    """The user's own assignment of a file, or None. An empty list is "ignore it"."""
    mappings = (decisions or {}).get("mappings") or {}
    keys = mappings.get(ident, mappings.get(relative))
    return [keys] if isinstance(keys, str) else keys


def _label(relative):
    path = PurePosixPath(unicodedata.normalize("NFKC", relative).replace("\\", "/"))
    return str(path.with_suffix("")).casefold()


def _shared_prefix(one, other):
    count = 0
    for a, b in zip(one, other, strict=False):
        if a != b:
            break
        count += 1
    return count


def _owner(relative, films):
    """The film whose name or folder a file carries. None when its name does not tell
    the films apart, as for a soundtrack that belongs to the whole box."""
    label = _label(relative)
    scores = sorted(
        ((_shared_prefix(label, _label(name)), ident) for ident, name in films.items()),
        reverse=True,
    )
    if len(scores) < 2 or scores[0][0] == scores[1][0]:
        return None
    # Beyond what the films share, the first word that sets this one apart has to be
    # there whole: "Audio" is not a file of "Alpha".
    (_, ident), (common, _) = scores[:2]
    word = re.match(r"[\W_]*[^\W_]+", _label(films[ident])[common:])
    tail = label[common:]
    if not word or not tail.startswith(word[0]) or re.match(r"[^\W_]", tail[len(word[0]) :]):
        return None
    return ident


def _claimed(neighbours, ident, relative):
    """Whether another movie collection on the same download takes this file, and
    whether a person said so."""
    for other in neighbours:
        keys = decided(other, ident, relative)
        if keys:
            return True, True
        if keys is None and film_matches(other["work"], relative):
            return True, False
    return False, False


def sort_files(collection, assets, decisions, neighbours=None):
    """Split a movie collection's downloads into its film, reels and other films.

    ``neighbours`` maps a transfer to the other movie collections that use it, each with
    its ``work`` and ``mappings``. Files of another film are left out: the film itself
    stays (as "film") only while no collection has it, so that it can be asked about.
    Nothing changes while the collection's own film has not been found.
    """
    if (collection.get("work") or {}).get("kind") != "movie":
        return Sorted(assets, {})
    by_transfer = defaultdict(list)
    for asset in assets:
        by_transfer[asset.get("transfer_id")].append(asset)
    roles, dropped = {}, set()
    for transfer, members in by_transfer.items():
        if transfer:
            found, gone = _sort_transfer(
                collection, members, decisions or {}, (neighbours or {}).get(transfer, ())
            )
            roles.update(found)
            dropped |= gone
    return Sorted([a for a in assets if asset_id(a)[0] not in dropped], roles)


def _sort_transfer(collection, members, decisions, neighbours):
    by_hand = set(decisions.get("extra_assets") or ())
    own, others, rest = {}, {}, {}
    claimed = set()
    for asset in members:
        ident, relative = asset_id(asset)
        keys = decided(decisions, ident, relative)
        if keys is None and (picked := confirmed_key(asset.get("selected"), relative)) is not None:
            keys = [picked] if picked else []  # 提交下载时定过的
        video = classify_in(collection, relative) == "video"
        if keys:
            own[ident] = asset
        elif keys is not None:
            if ident not in by_hand and video:
                others[ident] = asset  # ignored: its reels are not wanted here either
        elif not video:
            rest[ident] = relative
        else:
            taken, by_person = _claimed(neighbours, ident, relative)
            matched = source_keys(relative, collection, release=asset.get("release", ""))[0]
            if matched and not by_person:
                own[ident] = asset
            else:
                others[ident] = asset
                if taken:
                    claimed.add(ident)
    if not own:
        return {}, set()
    largest = max(int(a.get("size") or 0) for a in own.values())
    roles, films = {}, {}
    for ident, asset in others.items():
        _, relative = asset_id(asset)
        ignored = decided(decisions, ident, relative) is not None
        size = int(asset.get("size") or 0)
        # "#1 前編" counts films; "Show - 01" is an episode of something else.
        name = PurePosixPath(relative.replace("\\", "/")).name
        numbered = not film_marked(name) and bool(
            episode_evidence(relative, work=collection["work"]).numbers
        )
        if not numbered and not ignored and ident not in claimed and 0 < size * REEL_SHARE < largest:
            roles[ident] = "extra"
            rest[ident] = relative
        elif ident in claimed or size * REEL_SHARE >= largest > 0:
            films[ident] = relative
            if ident not in claimed and not ignored and not numbered:
                roles[ident] = "film"
    if not films:
        return roles, set()
    names = {**films, **{ident: asset_id(a)[1] for ident, a in own.items()}}
    foreign = {ident for ident, relative in rest.items() if _owner(relative, names) in films}
    for ident in foreign:
        roles.pop(ident, None)
    return roles, foreign | claimed


_SEGMENT = re.compile(r"(?:^|[\W_])(?:cd|dis[ck]|dvd|pt)[ ._-]*\d+(?=$|[\W_])")


def describe_unmatched(collection, listing, length):
    """给还没对上的电影文件补上实测片长和分段标记，供用户核对是不是这部电影。

    只补说明，不改对应：文件名里的数字不能说明是哪一部。``length(文件)`` 返回秒数，
    读不出来时为 0。"""
    if (collection.get("work") or {}).get("kind") != "movie":
        return
    waiting = [v for v in listing if not v["keys"] and v["mapping"] is None]
    outline = [re.sub(r"\d+", "#", _label(v["relative"])) for v in waiting]
    for video, name in zip(waiting, outline, strict=True):
        if duration := length(video):
            video["duration_seconds"] = duration
        # "Film CD1"，或者几个文件除了数字都一样："Film Part 1"、"Film Part 2"。
        if _SEGMENT.search(PurePosixPath(_label(video["relative"])).name) or (
            outline.count(name) > 1 and re.search(r"(?:part|vol(?:ume)?)[ ._-]*#", name)
        ):
            video["segment"] = True
