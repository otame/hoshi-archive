"""Media identities, local-container inspection and Plex paths."""

import errno
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import threading
import time
import unicodedata
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from functools import lru_cache
from pathlib import Path, PurePosixPath

from ..bd_structure import (
    bonus_material,
    episode_evidence,
    episode_title_conflicts,
    fold_title,
    in_specials_directory,
    mask_titles,
    seasons_in,
    titles_of,
    work_names,
)
from ..logging_setup import log_swallowed
from ..orders import follows_broadcast
from ..release_seasons import named_part, part_offset
from ..release_titles import names_film, other_chapter
from ..settings_ui import settings_metadata

log = logging.getLogger(__name__)


def issue(code, message, **context):
    return {"code": code, "message": message, **context}


class MediaError(ValueError):
    def __init__(self, code, message, *, field=None, target=None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.metadata = settings_metadata(field, target=target)

    def issue(self, **context):
        return {"code": self.code, "message": self.message, **self.metadata, **context}


# The subtitle page asks for an archive password when it sees one of these codes.
PASSWORD_CODES = {"ARCHIVE_PASSWORD", "ARCHIVE_PASSWORD_WRONG"}


def password_needed():
    return MediaError("ARCHIVE_PASSWORD", "压缩包已加密，请输入解压密码")


def password_wrong(message="解压密码不正确"):
    return MediaError("ARCHIVE_PASSWORD_WRONG", message)


# Without a password check value, a wrong password only shows up as damaged data.
WRONG_OR_DAMAGED = "解压密码不正确，或压缩包已损坏"


def token(value):
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def stamp(path):
    """File identity that can be stored. Slot 0 is reserved and always zero.

    Device numbers are assigned at mount time (btrfs subvolumes, network shares), so
    a stored one stops matching after a reboot even though the file is untouched.
    """
    st = Path(path).stat()
    return [0, st.st_ino, st.st_size, st.st_mtime_ns]


def source_matches(row):
    """Check a report row against the same asset and file identity used by the planner."""
    if not row.get("source") or not row.get("source_identity"):
        return False
    asset = (
        "library:" + row["key"] if row.get("mapping") == "previous"
        else row["transfer_id"] + ":" + row["relative"]
    )
    try:
        return token([asset, row["source"], stamp(row["source"])]) == row["source_identity"]
    except OSError:
        return False


def stable_stamp(signature):
    """Normalize a signature stored by an earlier version, which kept the device number."""
    return [0, *signature[1:]]


def same_stamp(one, other):
    return bool(one and other) and stable_stamp(one) == stable_stamp(other)


def legacy_stamp(path):
    st = Path(path).stat()
    return [st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns]


def stamp_tokens(path):
    """The current identity token and the one an earlier version would have stored."""
    current = stamp(path)
    return token(current), token([Path(path).stat().st_dev, *current[1:]])


_watch = threading.local()


@contextmanager
def watching(callback):
    """Call `callback` with the size of every block read here by this thread. It may raise
    to stop a long copy, comparison or remux."""
    _watch.callback = callback
    try:
        yield
    finally:
        _watch.callback = None


def progressed(size=0):
    callback = getattr(_watch, "callback", None)
    if callback is not None:
        callback(size)


class Watched:
    """Hash a file while it is being read, and report every block to `watching`."""

    def __init__(self, stream):
        self.stream, self.name = stream, stream.name
        self.sha = hashlib.sha256()

    def read(self, size=-1):
        data = self.stream.read(size)
        self.sha.update(data)
        progressed(len(data))
        return data


def digest(path):
    with Path(path).open("rb") as stream:
        if getattr(_watch, "callback", None) is None:
            return hashlib.file_digest(stream, "sha256").hexdigest()
        reader = Watched(stream)
        while reader.read(1024 * 1024):
            pass
        return reader.sha.hexdigest()


def confined(path, roots):
    path = Path(path)
    resolved = path.resolve()
    # During a concurrent rename Windows can return an extended-length path
    # for an ordinary drive path. Resolve the original name again and subject
    # the fresh result to the same containment check, including symlinks.
    if os.name == "nt" and resolved.drive.startswith("\\\\?\\") and not path.drive.startswith("\\\\?\\"):
        resolved = path.resolve()
    if not any(resolved.is_relative_to(Path(r).resolve()) for r in roots if r):
        raise MediaError("PATH_ESCAPE", "文件位于已配置的目录之外")
    return resolved


# What a file system without hard links (SMB, exFAT, some FUSE mounts) answers to link().
_NO_LINKS = (errno.EPERM, errno.EACCES, errno.EOPNOTSUPP, errno.ENOSYS, errno.EINVAL)
_NO_EXCLUSIVE_RENAME = (errno.ENOSYS, errno.EINVAL, errno.EOPNOTSUPP)


def _rename_exclusive(src, dst):
    """The kernel's rename-unless-it-exists. Returns 0, or the errno it failed with
    (ENOSYS where there is no such call)."""
    import ctypes

    libc = ctypes.CDLL(None, use_errno=True)
    if hasattr(libc, "renameat2"):  # Linux, RENAME_NOREPLACE
        failed = libc.renameat2(-100, os.fsencode(src), -100, os.fsencode(dst), 1)
    elif hasattr(libc, "renamex_np"):  # macOS, RENAME_EXCL
        failed = libc.renamex_np(os.fsencode(src), os.fsencode(dst), 4)
    else:
        return errno.ENOSYS
    return ctypes.get_errno() if failed else 0


def rename_new(src, dst, *, keep=False, strict=False):
    """Give the file at ``src`` the name ``dst``. An existing ``dst`` is never replaced:
    that raises FileExistsError and leaves both files alone.

    On return ``src`` is gone. With ``keep`` the old name is left in place wherever the
    file system has hard links, so that a move of several files can create every new name
    before the first old one goes; the caller then removes the old names it still finds.
    """
    src, dst = Path(src), Path(dst)
    if keep:
        try:
            os.link(src, dst)
            return
        except OSError as exc:
            if exc.errno not in _NO_LINKS:
                raise
    if os.name == "nt":
        os.rename(src, dst)  # Fails there when the target exists.
        return
    failed = _rename_exclusive(src, dst)
    if not failed:
        return
    if failed not in _NO_EXCLUSIVE_RENAME:
        raise OSError(failed, os.strerror(failed), str(dst))
    if not keep:
        try:
            os.link(src, dst)
        except OSError as exc:
            if exc.errno not in _NO_LINKS:
                raise
        else:
            # link() refuses an existing name just as well; the private name goes at once,
            # or a second link would be left beside the published file.
            os.unlink(src)
            return
    # Inventory and replacement recovery cannot tolerate a prechecked POSIX
    # rename racing another writer. Retain the source on unsupported volumes.
    if strict:
        raise OSError(errno.EOPNOTSUPP, os.strerror(errno.EOPNOTSUPP), str(dst))
    # Neither call exists on this file system: looking first is all that is left.
    if dst.exists() or dst.is_symlink():
        raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), str(dst))
    os.rename(src, dst)


def folded_path(path: str | Path) -> str:
    """Compare stored names without resolving symlinks that may have changed since publication."""
    return unicodedata.normalize("NFC", str(path)).casefold()


def clean_segment(name, limit=170):
    name = unicodedata.normalize("NFC", str(name))
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip().rstrip(". ")
    if not name or name in (".", ".."):
        raise MediaError("INVALID_NAME", "文件名为空")
    if re.match(r"^(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\.|$)", name, re.IGNORECASE):
        name = "_" + name
    # Reserve room for the year, provider ID, episode and extension.
    while len(name.encode("utf-8")) > limit:
        name = name[:-1]
    name = name.rstrip(". ")
    if not name or name in (".", ".."):
        raise MediaError("INVALID_NAME", "文件名为空")
    return name


def episode_key(season, number):
    return f"S{int(season):02d}E{int(number):02d}"


VIDEO_SUFFIXES = (
    ".mkv",
    ".mp4",
    ".m4v",
    ".avi",
    ".m2ts",
    ".ts",
    ".webm",
    ".mov",
    ".wmv",
    ".asf",
    ".mpg",
    ".mpeg",
    ".mts",
    ".m2t",
    ".ogm",
    ".flv",
    ".rmvb",
    ".rm",
    ".divx",
    ".3gp",
)
# Downloaded media must be self-contained. Playlist/concat demuxers can follow
# filesystem references even when the only enabled protocol is "file".
NATIVE_MEDIA_FORMATS = (
    "matroska,webm,mov,mp4,m4a,3gp,3g2,mj2,avi,mpeg,mpegts,flv,asf,rm,"
    "aac,ac3,eac3,dts,dtshd,truehd,mlp,flac,wav,w64,mp3,ape,tak,wv,ogg,tta,aiff"
)
AUDIO_SUFFIXES = frozenset(
    {
        ".mka",
        ".ac3",
        ".eac3",
        ".ec3",
        ".ddp",
        ".dts",
        ".dtshd",
        ".dtsma",
        ".dts-hd",
        ".thd",
        ".truehd",
        ".flac",
        ".aac",
        ".m4a",
        ".wav",
        ".w64",
        ".mp3",
        ".ape",
        ".tak",
        ".wv",
        ".ogg",
        ".opus",
        ".wma",
        ".tta",
        ".aiff",
        ".aif",
    }
)
FONT_SUFFIXES = frozenset({".ttf", ".ttc", ".otf", ".otc", ".woff", ".woff2"})


def classify(relative, season=None, work=None):
    rel = unicodedata.normalize("NFKC", str(relative)).replace("\\", "/")
    suffix = PurePosixPath(rel).suffix.lower()
    if re.search(r"(?:^|/)BDMV(?:/|$)", rel, re.IGNORECASE) or suffix == ".iso":
        return "disc"
    # Playable material takes precedence over incidental parent labels.
    if suffix in VIDEO_SUFFIXES:
        return "extra" if bonus_material(rel, season, work) else "video"
    if suffix in FONT_SUFFIXES:
        return "fonts"
    if suffix in AUDIO_SUFFIXES:
        return "audio"
    if suffix in (
        ".png",
        ".jpg",
        ".jpeg",
        ".webp",
        ".bmp",
        ".tif",
        ".tiff",
        ".avif",
    ) or re.search(
        r"(?:^|/)(?:scans?|screenshots?|booklets?|artwork|扫图|掃圖)(?:[ /._-]|$)",
        rel,
        re.IGNORECASE,
    ):
        return "scans"
    if re.search(r"(?:^|[ /._\[(-])fonts?(?:$|[ /._\])\-])", rel, re.IGNORECASE):
        return "fonts"
    return "auxiliary"


def classify_in(collection, relative):
    """Classify a release member within the scope of one order."""
    specials = any(t.get("season") == 0 for t in collection["targets"])
    # A confirmed OVA series is numbered as a regular season by the metadata provider.
    if specials or collection.get("specials_as_episodes"):
        return classify(relative, 0, collection.get("work"))
    return classify(relative, None, collection.get("work"))


def infer_keys(relative):
    evidence = episode_evidence(relative)
    if evidence.season is None or not evidence.numbers:
        return [], evidence.reason if evidence.reason.startswith(
            "MAPPING"
        ) else "MAPPING_REQUIRED"
    return [episode_key(evidence.season, e) for e in evidence.numbers], evidence.reason


def _title_matches(work, value):
    src = fold_title(value)
    return any(
        len(n) >= 2 and n in src for n in (fold_title(v) for v in work_names(work) if v)
    )


def film_matches(work, path):
    # Do not run Path.stem over an already extracted title: e.g. "Dr. STONE".
    name = str(path).replace("\\", "/").rsplit("/", 1)[-1]
    if work.get("kind") != "movie":
        return _title_matches(work, name)
    # A pack can hold both halves of a film: "前編" is not the "後編" of the same title.
    return not other_chapter(work, name) and (
        _title_matches(work, name) or names_film(work, name)
    )


def episode_identity_conflicts(work, relative):
    return episode_title_conflicts(
        work, episode_evidence(relative).title_prefix, relative=relative
    )


def _running_drift(block, offset, drift):
    """Running number minus selected episode, which a whole season shares.

    Returns ``(True, drift)``, with ``drift`` still None while no file gives a running
    number, or ``(False, None)`` when the files disagree.
    """
    for evidence in block:
        for local, total in zip(evidence.numbers, evidence.running):
            value = total - (local + offset)
            if drift is None:
                drift = value
            elif value != drift:
                return False, None
    return True, drift


def season_continuations(paths, collection, release=""):
    """Release season labels that are only later episodes of one selected season.

    A BD pack can label the second cour of one long provider season as a season of
    its own: for a 24-episode season 1, "S1 [01]-[12]" is followed by "S2 [13]-[24]",
    "S2 [01]-[12]", "S2 [01(13)]" or "S2 [13(01)]". A label joins the selected season
    when, in the same release, its numbers either carry straight on from the previous
    label or restart at 01, the selection reaches that far, and any running numbers
    agree. A release title such as "[S1-2 Fin]" over files without season labels can
    say the same (see ``_release_range``).
    Returns ``{release season: (selected season, episode offset)}``.
    """
    work = collection.get("work") or {}
    if work.get("kind") == "movie":
        return {}
    reach = {}
    for target in collection.get("targets") or []:
        if target.get("season") and target.get("episode") is not None:
            season = int(target["season"])
            reach[season] = max(reach.get(season, 0), int(target["episode"]))
    if not reach:
        return {}
    blocks = {}
    for raw in paths:
        rel = unicodedata.normalize("NFKC", str(raw)).replace("\\", "/")
        if PurePosixPath(rel).suffix.lower() not in VIDEO_SUFFIXES or bonus_material(
            rel, None, work
        ):
            continue
        evidence = episode_evidence(rel, release, work=work, use_release_season=False)
        if not evidence.numbers or evidence.season == 0:
            continue
        if episode_title_conflicts(work, evidence.title_prefix, release, rel):
            continue
        blocks.setdefault(evidence.season, []).append(evidence)
    if len(reach) == 1 and set(blocks) == {None}:
        if merged := _release_range(blocks[None], reach, release):
            return merged
        parts = collection.get("parts") or ()
        if not parts:
            return _selected_tail(blocks[None], collection["targets"], release)
        return _part_continuations(
            blocks, next(iter(reach)), parts, release, collection.get("pack_part")
        )
    if len(reach) == 1 and None in blocks:
        # "Title [01]" beside "Title S2 [01]": the unlabelled files open the season.
        blocks.setdefault(next(iter(reach)), blocks[None])
    continued = {}
    for season, last_selected in reach.items():
        if season not in blocks:
            continue
        # Counted since season one, the running number of season one is its episode.
        agree, drift = _running_drift(blocks[season], 0, 0 if season == 1 else None)
        if not agree:
            continue
        last = max(n for evidence in blocks[season] for n in evidence.numbers)
        label = season + 1
        while label in blocks:
            numbers = {n for evidence in blocks[label] for n in evidence.numbers}
            if min(numbers) == last + 1:
                offset = 0
            elif min(numbers) == 1:
                offset = last
            else:
                break
            if min(numbers) + offset > last_selected:
                break
            agree, drift = _running_drift(blocks[label], offset, drift)
            if not agree:
                break
            continued[label] = (season, offset)
            last, label = max(numbers) + offset, label + 1
    if not continued and len(reach) == 1:
        return _part_continuations(
            blocks, next(iter(reach)), collection.get("parts") or (), release,
            collection.get("pack_part"),
        )
    return continued


def _release_range(block, reach, release):
    """Release seasons that the one selected season already counts straight through.

    "[Group] Title [S1-2 Fin]" with files "[01]" to "[25]": only the release title names
    seasons, and the provider lists all 25 episodes as one season. The files carry no
    season of their own, number on from 01 without gaps or repeats, and stay within the
    selected episodes. Returns ``{release season: (selected season, 0)}``, or ``{}``.
    """
    labels = seasons_in(unicodedata.normalize("NFKC", str(release or "")))
    ((season, last_selected),) = reach.items()
    if len(labels) < 2 or labels != set(range(season, max(labels) + 1)):
        return {}
    numbers = [n for evidence in block for n in evidence.numbers]
    if (
        any(evidence.running for evidence in block)
        or len(numbers) != len(set(numbers))
        or set(numbers) != set(range(1, max(numbers) + 1))
        or max(numbers) > last_selected
    ):
        return {}
    return {label: (season, 0) for label in labels if label != season}


def _selected_tail(block, targets, release):
    """A release title that calls the selected end of a season a season of its own, when
    nothing is known about the season's parts.

    "Title 第二季" with files "Title II - 13" to "- 25": the files name no season, number
    on from the episodes before them, and are exactly the regular episodes selected, none
    more and none less. A second season that restarts at 01 never looks like this.
    Returns ``{release season: (selected season, 0)}``, or ``{}``.
    """
    labels = seasons_in(unicodedata.normalize("NFKC", str(release or "")))
    wanted = {(int(t["season"]), int(t["episode"])) for t in targets if t.get("season")}
    (season,) = {s for s, _ in wanted}
    numbers = [n for evidence in block for n in evidence.numbers]
    if (
        len(labels) != 1
        or min(labels) <= season
        or any(evidence.running for evidence in block)
        or len(numbers) != len(set(numbers))
        or min(numbers) == 1
        or {(season, n) for n in numbers} != wanted
    ):
        return {}
    return {labels.pop(): (season, 0)}


def _part_continuations(blocks, season, parts, release, pinned=None):
    """A release that holds one later part of the selected season on its own
    (``release_seasons.parts``): a sequel the provider merged into the season, or the
    second half of a split season.

    Its files either all carry the season releases call that part ("S2 [01]",
    "Title II - 01"), or carry no other season while the release title names the part
    ("Show S2", "Show Part 2"). Their numbers are the part's own or restart at 01;
    any running numbers must agree.
    """
    seasons = {label for label in blocks if label is not None}
    if not parts or len(seasons) > 1 or not blocks:
        return {}
    source = next(iter(seasons), None)
    pointed, chosen = named_part(release, parts, season)
    if pinned:
        if pointed and chosen != pinned:
            return {}
        pointed, chosen = True, pinned
    if source in (None, season):
        part = chosen
    elif None in blocks:
        return {}
    else:
        part = next(
            (
                p
                for p in parts
                if p.get("label") == source and p.get("season") == season
            ),
            None,
        )
        if pointed and chosen != part:
            return {}
    if not part:
        return {}
    offset = part_offset({n for e in blocks[source] for n in e.numbers}, part)
    if offset is None:
        return {}
    agree, _ = _running_drift(blocks[source], offset, 0)
    if not agree:
        return {}
    if source in (None, season) and not offset and not pinned:
        # Files that already use the part's own numbers need no entry, except when the
        # release title would lend them the season it calls this part.
        label = part.get("label")
        named = source is None and label in seasons_in(
            unicodedata.normalize("NFKC", str(release or ""))
        )
        return {label: (season, 0)} if named else {}
    return {source or season: (season, offset)}


_plan_local = threading.local()


@contextmanager
def plan_caches():
    """在单次 build_plan 内复用 transfer_continuations 与同目录字幕扫描结果。"""
    before = getattr(_plan_local, "caches", None)
    _plan_local.caches = {
        "continuations": {},
        "roots": {},
        "sidecar_dirs": {},
    }
    try:
        yield _plan_local.caches
    finally:
        _plan_local.caches = before


def active_plan_caches():
    return getattr(_plan_local, "caches", None)


def transfer_continuations(assets, collection):
    """``season_continuations`` of each download's files, keyed by transfer ID."""
    caches = active_plan_caches()
    cache_key = None
    if caches is not None:
        cache_key = (id(assets), len(assets), id(collection))
        cached = caches["continuations"].get(cache_key)
        if cached is not None:
            return cached
    manifests, releases, parts, pinned = {}, {}, {}, {}
    shifted = {}
    for asset in assets:
        transfer = asset.get("transfer_id")
        if not transfer:
            continue
        if (scope := asset.get("selected")) and scope["keys"] != ["movie"]:
            seasons = {int(key[1:].partition("E")[0]) for key in scope["keys"]} - {0}
            if scope.get("offset") and len(seasons) == 1:
                # 用户定的集号偏移也用在包里的字幕上。
                season = next(iter(seasons))
                shifted[transfer] = {season: (season, scope["offset"])}
        elif asset.get("season_fixed") and len(keys := asset.get("link_target_keys") or ()) == 1:
            # 订阅指定了季号：同包的字幕、音轨写的季号也算作这一季。
            own = int(keys[0][1:].partition("E")[0])
            named = f"{asset.get('relative') or Path(asset['path']).name}/{asset.get('release') or ''}"
            shifted.setdefault(transfer, {}).update({
                label: (own, int(asset.get("episode_offset") or 0))
                for part in unicodedata.normalize("NFKC", named).split("/")
                for label in seasons_in(part) - {0, own}
            })
        manifests.setdefault(transfer, []).append(
            asset.get("relative") or Path(asset["path"]).name
        )
        if asset.get("release"):
            releases.setdefault(transfer, asset["release"])
        # The parts of the season this download was accepted for, saved with it.
        if asset.get("parts"):
            parts.setdefault(transfer, asset["parts"])
        if asset.get("pack_part"):
            pinned.setdefault(transfer, asset["pack_part"])
    result = {
        transfer: continued
        for transfer, paths in manifests.items()
        if (
            continued := shifted.get(transfer)
            or season_continuations(
                paths,
                {**collection, "parts": parts[transfer], "pack_part": pinned.get(transfer)}
                if transfer in parts
                else collection,
                releases.get(transfer, ""),
            )
        )
    }
    if caches is not None and cache_key is not None:
        caches["continuations"][cache_key] = result
    return result


_FILE_DATE = re.compile(
    r"(?<!\d)((?:19[6-9]\d|20\d\d))[-._](0[1-9]|1[0-2])[-._](0[1-9]|[12]\d|3[01])(?!\d)"
    r"|(?<!\d)((?:19[6-9]\d|20\d\d))(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])(?!\d)"
)


def extract_air_date(value):
    """文件名里明确写着的播出日期（YYYY-MM-DD），没有或有多个不同日期时返回空字符串。"""
    text = unicodedata.normalize("NFKC", str(value or ""))
    found = set()
    for match in _FILE_DATE.finditer(text):
        y, m, d = (match[1], match[2], match[3]) if match[1] else (match[4], match[5], match[6])
        found.add(f"{y}-{m}-{d}")
    return next(iter(found)) if len(found) == 1 else ""


def runtime_matches(duration_seconds, target_minutes):
    """核对视频实测时长（秒）与元数据片长（分钟）是否相符；任一缺失时返回 None。"""
    try:
        actual = float(duration_seconds or 0)
        expected = float(target_minutes or 0) * 60.0
    except (TypeError, ValueError):
        return None
    if actual <= 0 or expected <= 0:
        return None
    return abs(actual - expected) <= max(90.0, expected * 0.25)


def _default_season(seasons, evidence, relative, work, *, specials_as_episodes=False):
    """The selected season of a numbered file that names no season itself.

    Specials selected beside one regular season leave no doubt: "[01]" is an episode of
    that season and "[SP01]" or "OVA 2" is the special with that number. A file marked
    as bonus material or an SP/OVA never falls back to a regular season unless the
    collection explicitly maps an OVA series as regular episodes.
    """
    regular = seasons - {0}
    if evidence.special:
        if 0 in seasons:
            return 0
        return next(iter(seasons)) if specials_as_episodes and len(seasons) == 1 else None
    if 0 not in seasons or not regular:
        if len(seasons) == 1:
            season = next(iter(seasons))
            if season > 0 and not specials_as_episodes and bonus_material(relative, None, work):
                return None
            return season
        return None
    if len(regular) == 1 and not bonus_material(relative, None, work):
        return next(iter(regular))
    return None


def special_by_title(relative, targets, work, *, duration=None):
    """Accept only a unique, complete special title, cross-checking date and runtime."""
    path = PurePosixPath(str(relative).replace("\\", "/"))
    scoped = in_specials_directory(relative)
    parts = (path.name,) if scoped else path.parts
    if bonus_material(str(path), 0, work) or any(
        hints and 0 not in hints for hints in map(seasons_in, parts)
    ):
        return []
    file_date = extract_air_date(path.stem)
    stem = mask_titles(unicodedata.normalize("NFKC", path.stem), titles_of(work))
    stem = _FILE_DATE.sub(" ", stem)
    tags = re.findall(r"[\[【(（]([^\]】)）]+)[\]】)）]", stem)
    plain = re.sub(r"[\[【(（][^\]】)）]*[\]】)）]", " ", stem)
    # Don't turn another show's title followed by a shared tag into a match.
    plain = re.sub(r"(?i)(?:^|[\W_])(?:OVA|OAD|SP|special|S00)(?=$|[\W_])", " ", plain)
    names = {fold_title(plain)} if fold_title(plain) else {fold_title(v) for v in tags}
    if scoped:
        # Only propose a complete segment after a known short-series marker.
        for value in [plain, *tags]:
            match = re.search(
                r"(?i)(?:\bbreak[ ._-]+time\b|小[剧劇][场場]|ミニアニメ|迷你[动動][画畫])"
                r"[\W_]+(.+)$", value,
            )
            if match:
                names.add(fold_title(match[1]))
    matches = []
    for target in targets:
        if target.get("season") != 0:
            continue
        title = fold_title(target.get("title") or "")
        if len(title) < 3 or title.isdecimal() or title in {
            "ova", "oad", "special", "specials", "bonus", "extra", "特别篇", "特別篇",
        }:
            continue
        if title not in names:
            continue
        target_date = str(target.get("date") or "")[:10]
        if file_date and target_date and file_date != target_date:
            continue
        if runtime_matches(duration, target.get("runtime")) is False:
            continue
        matches.append(episode_key(0, target["episode"]))
    return matches if len(matches) == 1 else []


def source_keys(relative, collection, *, release="", continuations=None):
    """Map a selected release member to the provider's saved season/episode numbering.

    ``continuations`` comes from ``season_continuations`` over the member's release.
    """
    work = collection["work"]
    path = PurePosixPath(str(relative).replace("\\", "/"))
    if work["kind"] == "movie":
        # A generic feature inside a folder bearing the verified movie title is common on BD.
        generic = re.fullmatch(
            r"(?:movie|main[ ._-]*feature|feature|本編|正片|\d{1,3})",
            path.stem,
            re.IGNORECASE,
        )
        if (
            film_matches(work, path.name)
            or generic
            and any(_title_matches(work, part) for part in (*path.parts[:-1], release))
        ):
            return ["movie"], "movie_identity"
        return [], "MAPPING_REQUIRED"
    seasons = {t["season"] for t in collection["targets"]}
    continuations = continuations or {}
    # A pack whose own labels were read as one season outranks its "S1-2" title.
    separate = len(seasons) > 1 or 0 in seasons
    evidence = episode_evidence(
        relative, release, work=work, use_release_season=not (continuations or separate)
    )
    # A short's local [01] can restart many times under a single season root.
    # Only explicit S00 numbering or a confirmed mapping can disambiguate it.
    if (
        in_specials_directory(relative)
        and evidence.numbers
        and not (evidence.season == 0 and evidence.reason == "explicit")
        and not evidence.special
        and not collection.get("specials_as_episodes")
    ):
        return [], "MAPPING_REQUIRED"
    if 0 in seasons and evidence.season is None and not evidence.numbers:
        if evidence.reason not in {"MAPPING_CONFLICT", "DECIMAL_OR_RECAP"}:
            special = special_by_title(relative, collection["targets"], work)
            if special:
                return special, "special_title"
    # A pack headed "S1" can contain an S00E01 or SP01. Conversely an
    # unnumbered season in a multi-season title is not proof of a file's season.
    independent = (0 in seasons and (evidence.special or evidence.season == 0)) or (
        len(seasons) > 1 and evidence.season is not None
    )
    if separate and release and not continuations and not independent:
        evidence = episode_evidence(relative, release, work=work)
    if evidence.season is None and evidence.numbers:
        default = _default_season(
            seasons,
            evidence,
            relative,
            work,
            specials_as_episodes=bool(collection.get("specials_as_episodes")),
        )
        if default is not None:
            evidence = replace(evidence, season=default, reason="selected_season")
    if evidence.season is None or not evidence.numbers:
        return [], evidence.reason if evidence.reason.startswith(
            "MAPPING"
        ) else "MAPPING_REQUIRED"
    if episode_title_conflicts(work, evidence.title_prefix, release, relative):
        return [], "MAPPING_CONFLICT"
    season, offset = continuations.get(evidence.season, (evidence.season, 0))
    return [
        episode_key(season, n + offset) for n in evidence.numbers
    ], evidence.reason


def confirmed_key(scope, relative):
    """用户给这个文件定下的集号（空字符串表示不入库），没定过时为 ``None``。

    提交种子时记下的路径不带种子自己的目录名，下载器给出的带，所以按路径末尾对。"""
    name = unicodedata.normalize("NFKC", str(relative)).replace("\\", "/")
    chosen = {
        unicodedata.normalize("NFKC", path).replace("\\", "/"): key
        for path, key in ((scope or {}).get("files") or {}).items()
    }
    matched = [path for path in chosen if name == path or name.endswith("/" + path)]
    return chosen[max(matched, key=len)].partition("#")[0] if matched else None


def confirmed_part(scope, relative):
    """用户说明一集由几个文件连续组成时，这个文件是第几段；集号后面写成 ``S01E02#1``。"""
    name = unicodedata.normalize("NFKC", str(relative)).replace("\\", "/")
    for path, key in ((scope or {}).get("files") or {}).items():
        path = unicodedata.normalize("NFKC", path).replace("\\", "/")
        if "#" in key and (name == path or name.endswith("/" + path)):
            return int(key.partition("#")[2])
    return None


def whole_parts(numbers):
    """分段号是不是从第 1 段起、一段不缺也不重。"""
    numbers = list(numbers)
    return len(numbers) > 1 and None not in numbers and sorted(numbers) == list(
        range(1, len(numbers) + 1)
    )


def scoped_keys(relative, scope, collection, *, release=""):
    """只收指定几集的下载里，这个文件是哪几集：``(集号, 依据)``。

    ``scope`` 是 ``{"keys", "offset", "files"}``：选了哪几集、发布集号要加多少、逐个文件
    定下的集号。返回的集号可能不在所选范围内，由调用方判断；认不准的不猜，留给用户核对。
    ``collection["targets"]`` 要给整张片单的，特别篇按标题认时才看得出是不是别的集。
    """
    chosen = confirmed_key(scope, relative)
    if chosen is not None:
        return [chosen] if chosen else [], "confirmed"
    work = collection.get("work") or {}
    selected = {int(key[1:].partition("E")[0]) for key in scope["keys"]}
    regular = selected - {0}
    evidence = episode_evidence(relative, release, work=work, use_release_season=False)
    if evidence.is_decimal_or_recap:
        return [], "DECIMAL_OR_RECAP"
    if not evidence.numbers:
        if evidence.reason != "MAPPING_CONFLICT" and 0 in selected:
            if titled := special_by_title(relative, collection.get("targets") or [], work):
                return titled, "special_title"
        return [], evidence.reason
    if episode_title_conflicts(work, evidence.title_prefix, release, relative):
        return [], "MAPPING_CONFLICT"
    if not follows_broadcast(collection):
        return [], "MAPPING_REQUIRED"
    if evidence.special or evidence.season == 0:
        return [episode_key(0, n) for n in evidence.numbers], evidence.reason
    if evidence.season is None and (len(regular) != 1 or in_specials_directory(relative)):
        return [], "MAPPING_REQUIRED"  # 光写「01」说明不了它是哪一部特别篇，或者哪一季。
    season = next(iter(regular)) if evidence.season is None else evidence.season
    offset = int(scope.get("offset") or 0)
    if season not in regular and len(regular) == 1:
        # 发行包把同一季的后半叫作下一季（「S2 [01]」）。
        own = next(iter(regular))
        part = next(
            (p for p in collection.get("parts") or ()
             if p.get("season") == own and p.get("label") == season), None,
        )
        if offset and (part or seasons_in(release) == {season}):
            season = own
        elif part and (delta := part_offset(evidence.numbers, part)) is not None:
            season, offset = own, delta
    if season not in regular:
        offset = 0
    keys = [episode_key(season, n + offset) for n in evidence.numbers if n + offset > 0]
    return (keys, evidence.reason) if len(keys) == len(evidence.numbers) else ([], "MAPPING_REQUIRED")


def work_stem(work):
    """The title with a four-digit year, as used for movie files and legacy episode names."""
    title = clean_segment(work.get("title") or work.get("original_title"))
    year = str(work.get("year") or "")
    return f"{title} ({year})" if re.fullmatch(r"\d{4}", year) else title


def provider_tag(work):
    """The Plex agent hint for the folder name, such as tmdb-123, or None."""
    provider = work["provider"]
    ext_ids = work.get("external_ids") or {}
    if provider == "tmdb" or (provider == "tvdb" and work["kind"] != "movie"):
        return f"{provider}-{clean_segment(work['source_id'])}"
    if str(ext_ids.get("tmdb") or ext_ids.get("tmdb_id") or "").isdigit():
        return f"tmdb-{ext_ids.get('tmdb') or ext_ids['tmdb_id']}"
    if re.fullmatch(
        r"tt\d+", str(ext_ids.get("imdb") or ext_ids.get("imdb_id") or "")
    ):
        return f"imdb-{ext_ids.get('imdb') or ext_ids['imdb_id']}"
    return None


def plex_path(root, work, targets, suffix, naming=None):
    """Library path of a movie or of one (merged) episode.

    `naming` carries the folder and file-name settings (see naming.py). Without it,
    both TV shows and movies keep the original "Title (Year) {tmdb-ID}" layout.
    """
    from .naming import LEGACY_NAMING, episode_stem, movie_stem, show_folder

    naming = naming or LEGACY_NAMING
    if work["kind"] == "movie":
        folder = naming.folder or show_folder(work, naming.movie_folder_format)
        stem = movie_stem(work, naming.movie_template)
        return Path(root) / folder / (stem + suffix.lower())
    series = sorted((int(t["season"]), int(t["episode"])) for t in targets)
    season, first = series[0]
    if series != [(season, first + i) for i in range(len(series))]:
        raise MediaError("MAPPING_CONFLICT", "合并集只支持同一季内的连续剧集")
    folder = naming.folder or show_folder(work, naming.folder_format)
    stem = episode_stem(work, targets, naming.episode_template)
    return Path(root) / folder / f"S{season:02d}" / (stem + suffix.lower())


@lru_cache(maxsize=32)
def _which(name, path_env):
    return shutil.which(name, path=path_env)


def media_executable(name, config):
    exe = config.get(name) or os.environ.get(name.upper() + "_PATH")
    if not exe and name == "ffmpeg":
        probe_exe = config.get("ffprobe") or os.environ.get("FFPROBE_PATH")
        if probe_exe:
            sibling = Path(probe_exe).with_name("ffmpeg" + Path(probe_exe).suffix)
            if sibling.is_file():
                exe = str(sibling)
    exe = exe or _which(name, os.environ.get("PATH", ""))
    if not exe:
        raise MediaError(
            "PROBE_UNAVAILABLE" if name == "ffprobe" else "AUDIO_MUX_UNAVAILABLE",
            f"没有找到 {name}，请配置 {name.upper()}_PATH",
        )
    return str(exe)


_probed = threading.local()
_probe_store = threading.local()
_PROBE_LRU_MAX = 8192
_PROBE_DB_MAX = 20000
_probe_lru_lock = threading.Lock()
_probe_lru: OrderedDict = OrderedDict()
_probe_writes = 0


@contextmanager
def watching_probes(callback):
    """本线程每读完一个视频文件就告诉 callback，长任务靠它报告处理到哪了。"""
    before = getattr(_probed, "callback", None)
    _probed.callback = callback
    try:
        yield
    finally:
        _probed.callback = before


@contextmanager
def persistent_probe_cache(data_dir):
    """在本线程内启用 operations.sqlite3 的 probe_cache 持久化缓存，重启与硬链接复用探测结果。"""
    before = getattr(_probe_store, "data_dir", None)
    _probe_store.data_dir = data_dir
    try:
        yield
    finally:
        _probe_store.data_dir = before


def _probe_db_read(data_dir, cache_key):
    try:
        from .subtitles import database

        with database(data_dir) as db:
            row = db.execute(
                "SELECT payload FROM probe_cache WHERE cache_key=?", (cache_key,)
            ).fetchone()
        if not row:
            return None
        value = json.loads(row["payload"])
        if isinstance(value, dict) and value.get("streams"):
            return value
    except Exception:
        log_swallowed(log, "读取媒体信息缓存失败", logging.DEBUG)
    return None


def _probe_db_write(data_dir, cache_key, value):
    global _probe_writes
    try:
        from .subtitles import database

        raw = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        with database(data_dir) as db:
            db.execute(
                "INSERT OR REPLACE INTO probe_cache(cache_key, payload, updated) VALUES(?,?,?)",
                (cache_key, raw, time.time()),
            )
            _probe_writes += 1
            if _probe_writes % 500 == 0:
                db.execute(
                    """DELETE FROM probe_cache WHERE cache_key IN (
                           SELECT cache_key FROM probe_cache
                           ORDER BY updated DESC LIMIT -1 OFFSET ?
                       )""",
                    (_PROBE_DB_MAX,),
                )
    except Exception:
        log_swallowed(log, "写入媒体信息缓存失败", logging.DEBUG)


def probe(path, config, *, require_video=True, include_data_hash=False):
    st = Path(path).stat()
    signature = tuple(stamp(path))
    exe = media_executable("ffprobe", config)
    data_hash = bool(include_data_hash)
    if st.st_ino:
        mem_key = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, exe, data_hash)
    else:
        mem_key = (str(Path(path).resolve()), st.st_size, st.st_mtime_ns, exe, data_hash)
    with _probe_lru_lock:
        value = _probe_lru.get(mem_key)
        if value is not None:
            _probe_lru.move_to_end(mem_key)
    if value is None:
        data_dir = getattr(_probe_store, "data_dir", None)
        db_key = None
        if data_dir is not None:
            db_key = token(
                [
                    "ffprobe-v1",
                    st.st_ino if st.st_ino else str(Path(path).resolve()),
                    st.st_size,
                    st.st_mtime_ns,
                    Path(path).suffix.lower(),
                    exe,
                    data_hash,
                ]
            )
            value = _probe_db_read(data_dir, db_key)
        if value is None:
            value = _cached_probe(str(path), signature, exe, data_hash)
            if data_dir is not None and db_key is not None:
                _probe_db_write(data_dir, db_key, value)
        with _probe_lru_lock:
            _probe_lru[mem_key] = value
            _probe_lru.move_to_end(mem_key)
            while len(_probe_lru) > _PROBE_LRU_MAX:
                _probe_lru.popitem(last=False)
    if callback := getattr(_probed, "callback", None):
        callback(str(path))
    if require_video and not any(
        s.get("codec_type") == "video" for s in value["streams"]
    ):
        raise MediaError("PROBE_FAILED", "ffprobe 未能读取有效的视频轨")
    return value


def _cached_probe(path, signature, exe, include_data_hash=False):
    cmd = [
        exe,
        "-v",
        "error",
        "-protocol_whitelist",
        "file",
        "-format_whitelist",
        NATIVE_MEDIA_FORMATS,
        "-show_streams",
        "-show_format",
        "-show_chapters",
    ]
    if include_data_hash:
        cmd.extend(["-show_data_hash", "sha256"])
    cmd.extend(["-of", "json", str(Path(path).resolve())])
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            timeout=30,
            check=True,
            encoding="utf-8",
            errors="replace",
        )
        value = json.loads(result.stdout)
        if not value["streams"]:
            raise ValueError("missing streams")
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        raise MediaError("PROBE_FAILED", "ffprobe 未能读取媒体轨道") from exc
    if tuple(stamp(path)) != signature:
        raise MediaError("SOURCE_CHANGED", "探测期间源文件已变化")
    return value


def _clear_probe_cache():
    with _probe_lru_lock:
        _probe_lru.clear()


_cached_probe.cache_clear = _clear_probe_cache


def preprobe(paths, config, *, data_dir=None, max_workers=4):
    """Warm `_probe_lru` and persistent `probe_cache` in parallel for uncached video files."""
    if not paths:
        return
    try:
        exe = media_executable("ffprobe", config)
    except MediaError:
        return
    uncached = []
    seen = set()
    for raw in paths:
        if not raw:
            continue
        p = Path(raw)
        key_str = str(p)
        if key_str in seen:
            continue
        seen.add(key_str)
        try:
            st = p.stat()
        except OSError:
            continue
        mem_key = (
            (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, exe, False)
            if st.st_ino
            else (str(p.resolve()), st.st_size, st.st_mtime_ns, exe, False)
        )
        with _probe_lru_lock:
            if mem_key in _probe_lru:
                continue
        uncached.append(p)
    if len(uncached) < 2:
        return
    workers = min(max_workers, os.cpu_count() or 2, len(uncached))
    if workers < 2:
        return
    active_data_dir = data_dir if data_dir is not None else getattr(_probe_store, "data_dir", None)
    callback = getattr(_probed, "callback", None)

    def one(path):
        try:
            if active_data_dir is not None:
                with persistent_probe_cache(active_data_dir):
                    probe(path, config, require_video=False)
            else:
                probe(path, config, require_video=False)
            if callback is not None:
                callback(str(path))
        except (MediaError, OSError):
            pass

    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="ffprobe") as pool:
        list(pool.map(one, uncached))
