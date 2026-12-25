"""Compute a side-effect-free library plan from individually mapped source files."""

import hashlib
import re
from collections import defaultdict
from contextlib import nullcontext
from dataclasses import dataclass, field
from pathlib import Path
from typing import NamedTuple

from ..bd_structure import (
    bonus_kind,
    episode_evidence,
    in_specials_directory,
    titles_of,
)
from ..orders import follows_broadcast
from ..release_groups import credited_groups, preferred_name, same_group
from ..storage import media_choices
from . import audio_tracks, movie_parts
from .arc_mapping import subtitle_title_conflict
from .core import (
    MediaError,
    confined,
    film_matches,
    infer_keys,
    issue,
    legacy_stamp,
    persistent_probe_cache,
    plan_caches,
    plex_path,
    preprobe,
    probe,
    runtime_matches,
    stamp,
    stamp_tokens,
    token,
)
from .decisions import (
    chosen_subtitle_id,
    hardsub_file,
    is_hardsub_confirmed,
    is_waived,
    old_subtitles,
    sanitize_subtitles,
    subtitle_choice,
)
from .episode_audio import indexed_audio
from .extras import add_extras, extra_video_ids, held_subtitles, retiring_extras
from .ledger import (
    _load_transfer_metadata,
    active_versions,
    candidate_version_id,
    classify_source_text,
    has_bd_or_disc_source,
    is_dvd_source,
    legacy_version_id,
    tier_rank,
)
from .library_subtitles import (
    beside,
    other_edition,
    same_language,
    superseded,
    written_edition,
)
from .movie_pack import describe_unmatched, sort_files
from .mux_publish import mux_status
from .naming import configured_naming, show_naming
from .publish import (
    _path_key,
    _validate_destination,
    library_root,
    order_allowed,
    owns_file,
    plan_version,
    same_content,
    settings_stamp,
    source_roots,
    subtitle_owned,
)
from .release_assets import (
    indexed_subtitles,
    same_video_name,
    sidecar_files,
    written_suffix,
)
from .replace import (
    EXTRA_PREFIX,
    external_keys,
    film_subtitles,
    is_bd,
    plan_episode,
    plan_occupant,
    plan_outside,
    replaced_items,
    sibling_collections,
)
from .source_files import bundled_subtitles, nearby_subtitles, source_entries
from .subtitles import (
    TEXT,
    allowed,
    cautions,
    coverage,
    coverage_text,
    database,
    describe_subtitle,
    edition,
    fits_episode,
    language,
    pool,
    purpose,
    sample_tracks,
    settled_languages,
    text_language,
)


def _track_language(title, tags):
    """The title names the language first; a bare "Chinese" in it or in the old ISO
    639-2 field ("chi") takes the script from an IETF tag ("zh-Hans") when one says it."""
    found = [
        language(value)
        for value in (
            title,
            tags.get("language_ietf") or tags.get("language-ietf"),
            tags.get("language"),
        )
        if value
    ]
    known = [lang for lang in found if lang != "und"]
    if not known:
        return "und"
    if known[0] == "zh":
        return next((lang for lang in known if lang.startswith("zh-")), "zh")
    return known[0]


def _with_track_languages(streams, path):
    """Add each MKV subtitle track's LanguageBCP47, which ffprobe leaves out, to the
    stream's tags. Streams and tracks are paired in order, and only when both list the
    same subtitle tracks with the same old language code."""
    if Path(path).suffix.lower() != ".mkv":
        return streams
    from .matroska import subtitle_languages

    subtitles = [s for s in streams if s.get("codec_type") == "subtitle"]
    if not subtitles:
        return streams
    tracks = subtitle_languages(str(path), tuple(stamp(path)))
    if not any(bcp47 for _, bcp47 in tracks) or len(tracks) != len(subtitles):
        return streams
    for stream, (legacy, _) in zip(subtitles, tracks):
        reported = str((stream.get("tags") or {}).get("language") or "und")
        if reported.casefold() != legacy.casefold():
            return streams
    extra = {id(s): bcp47 for s, (_, bcp47) in zip(subtitles, tracks) if bcp47}
    return [
        (
            {**s, "tags": {"language_ietf": extra[id(s)], **(s.get("tags") or {})}}
            if id(s) in extra
            else s
        )
        for s in streams
    ]


def _embedded(streams, names=()):
    options = []
    for s in streams:
        if s.get("codec_type") != "subtitle":
            continue
        tags = {k.lower(): str(v) for k, v in (s.get("tags") or {}).items()}
        title = tags.get("title", "")
        lang = _track_language(title, tags)
        kind = (
            "partial"
            if (s.get("disposition") or {}).get("forced")
            else purpose(title, names)
        )
        if kind == "unknown" and lang in ("zh-Hans", "zh-Hant"):
            kind = "dialogue"
        idx = str(s.get("index", ""))
        options.append(
            {
                "id": "track:" + idx,
                "source": "embedded",
                "label": title or f"内封轨 {idx}",
                "language": lang,
                "purpose": kind,
                "trusted": True,
                "format": s.get("codec_name"),
                "bitmap": s.get("codec_name")
                in {"hdmv_pgs_subtitle", "dvd_subtitle", "dvb_subtitle"},
                **({"default": True} if (s.get("disposition") or {}).get("default") else {}),
            }
        )
    return options


def _collect_candidates(
    key,
    path,
    asset,
    media,
    loaded,
    roots,
    decisions,
    collection,
    indexed=None,
    published_db=None,
    version_id=None,
    source_identity=None,
    arc_names=(),
    all_arc_names=None,
):
    work_titles = titles_of(collection["work"])
    embedded = media.get("embedded")
    if embedded is None:
        embedded = _embedded(_with_track_languages(media["streams"], path), work_titles)
    options = [
        *embedded,
        *nearby_subtitles(path, roots, indexed, published_db, work_titles),
    ]
    seen = {o["id"] for o in options}
    selected_sub = chosen_subtitle_id(decisions, key, version_id=version_id)
    for original in loaded:
        if original["source"] in {"demo-online", "opensubtitles"} and (
            not source_identity or original.get("online_video") != [source_identity, version_id]
        ):
            continue
        if original["source"] == "bundled" and "bundle_transfer" in original:
            original = {**original, "trusted": True, "key": key}
            if original["purpose"] == "unknown" and (
                original["language"] in ("zh-Hans", "zh-Hant")
                or original.get("dialogue_timeline")
            ):
                original["purpose"] = "dialogue"
        reviewed = original.get("reviewed_for")
        if reviewed and (reviewed != key or selected_sub != original["id"]):
            continue
        bag_keys, _ = infer_keys(original["label"])
        if reviewed:
            bag_keys = [key]
        number_hint = original.get("episode_hint")
        if (
            not bag_keys
            and number_hint is not None
            and collection["work"]["kind"] == "tv"
            and follows_broadcast(collection)
        ):
            seasons = {
                t.get("season")
                for t in collection["targets"]
                if t.get("season") not in (None, 0)
            }
            if len(seasons) == 1 and film_matches(
                collection["work"], original["label"]
            ):
                # Scope candidate display to the matching episode. A number from
                # the archive alone never proves that two BD editions are timed alike.
                if key != f"S{next(iter(seasons)):02d}E{number_hint:02d}":
                    continue
        manual = original["id"] == selected_sub
        # Generic uploads are available for explicit assignment. Named episodes
        # and candidates scoped by a remote lookup cannot bleed into other rows.
        if (
            original.get("key")
            and original["key"] != key
            or bag_keys
            and key not in bag_keys
        ):
            continue
        if original["id"] in seen:
            continue
        item = dict(original)
        item.pop("online_video", None)
        if item.get("remote_id"):
            options = [o for o in options if o["id"] != item["remote_id"]]
        elif any(o.get("remote_id") == item["id"] for o in options):
            continue
        same_release = same_video_name(item["label"], path)
        group = re.match(r"\[([^\]]+)\]", path.stem)
        publisher = str(item.get("attribution", ""))
        explicit_release = group and bool(
            re.search(
                r"(?:适配|对应|匹配|timed\s+for)\s*[:：]?\s*"
                + re.escape(group[1])
                + r"(?:\s*版|\b)",
                publisher,
                re.I,
            )
        )
        item["trusted"] = bool(
            item.get("trusted")
            or item.get("season_matched")
            or same_release
            or (bag_keys and explicit_release)
        )
        if not bag_keys and not item.get("key") and not same_release:
            item["needs_assignment"] = not manual
        options.append(item)
        seen.add(item["id"])
    corrected = decisions.get("subtitle_languages") or {}
    for item in options:
        if item["id"] in corrected:
            item.update(language=corrected[item["id"]], language_source="user")
    try:
        duration = float(media["format"].get("duration") or 0)
    except (KeyError, ValueError):
        duration = 0
    for item in options:
        notes = cautions(item)
        if notes:
            item["warning"] = "；".join(notes)
        past = coverage(item, duration)
        if not past:
            continue
        where = "；".join([coverage_text(past, duration), *notes])
        if past["state"] == "body":
            item["invalid"] = "字幕时间轴超出视频：" + where
        elif past["state"] == "tail":
            item["warning"] = "对白都在片内，可以使用。超出的像是片尾说明或宣传：" + where
        else:
            item["warning"] = "有对白可能超出片长，核对后再选用：" + where
            # 除了片外这几条，别的都对得上：只差用户确认正片完整，不是没有字幕。
            item["past_end"] = bool(item.get("trusted") and not item.get("needs_assignment"))
            item["trusted"] = False
            item["needs_assignment"] = item["id"] != selected_sub
    if collection.get("work", {}).get("kind") == "tv":
        target = next((t for t in collection.get("targets") or () if t.get("key") == key), None)
        for item in options:
            if item.get("source") not in {"sidecar", "bundled"} or item.get("invalid"):
                continue
            # 片库自己写好的那份在写入前就对应过集号，label 是来源的原名，不拿来重新核对。
            if item.get("written"):
                continue
            conflict = subtitle_title_conflict(
                item.get("label", ""),
                target,
                collection.get("targets") or (),
                work=collection.get("work"),
                video_name=path.name,
                arc_names=arc_names,
                all_arc_names=all_arc_names,
            )
            if conflict:
                item["title_conflict"] = conflict
                item["warning"] = conflict
                item["trusted"] = False
                item["needs_assignment"] = item["id"] != selected_sub
    return options


def _select(options, key, decisions, policy, *, version_id=None):
    selected = chosen_subtitle_id(decisions, key, version_id=version_id)
    if selected:
        item = next(
            (o for o in options if selected in (o["id"], o.get("remote_id"))), None
        )
        if (
            item
            and not item.get("invalid")
            and item.get("purpose") != "partial"
            and item.get("language") not in ("en", "ja")
        ):
            if not policy.get("text_only") or not item.get("bitmap"):
                if (
                    item.get("language") != "zh-Hant"
                    or not policy.get("strict_simplified")
                    and policy.get("allow_traditional", True)
                ):
                    return (
                        item
                        if item.get("path") or item["source"] == "embedded"
                        else None
                    )
        # A previously chosen remote file may have expired. A suitable local
        # dialogue track can still satisfy the collection's policy.
        options = [
            o for o in options if o["source"] in {"embedded", "sidecar", "bundled"}
        ]
    eligible = [
        c
        for c in options
        if allowed(c, policy)
        and c.get("trusted")
        and not c.get("needs_assignment")
        and (c.get("path") or c["source"] == "embedded")
    ]

    def rank(c):
        origin = 0 if c["source"] in ("embedded", "sidecar", "bundled") else 1
        return (
            origin,
            not c.get("preferred_pack"),
            {"zh-Hans": 0, "zh-Hant": 1, "zh": 2}.get(c["language"], 3),
            c.get("attachment_priority", 4000),
        )

    if eligible:
        best = min(map(rank, eligible))
        choices = [c for c in eligible if rank(c) == best]
        if len(choices) == 1 or all(
            c["source"] in ("sidecar", "embedded", "bundled") for c in choices
        ):
            return choices[0]
    return None


def _option_group(option):
    asset = option.get("asset") or {}
    group = str(asset.get("release_group") or "").strip()
    if group:
        return group
    for text in (asset.get("release", ""), option.get("relative", "")):
        if text:
            groups = credited_groups(text)
            if groups:
                return groups[0]
    return ""


def _option_revision(option):
    asset = option.get("asset") or {}
    rev = int(asset.get("revision") or 0)
    if rev >= 1:
        return rev
    for text in (option.get("relative", ""), asset.get("release", "")):
        if text:
            ev = episode_evidence(text)
            if ev.revision > 1:
                return int(ev.revision)
    return 1


_BD_LOSSLESS_AUDIO = frozenset(
    {
        "flac",
        "truehd",
        "mlp",
        "alac",
        "wav",
        "pcm_s16le",
        "pcm_s24le",
        "pcm_s32le",
        "pcm_bluray",
    }
)
_BD_PGS_SUBTITLES = frozenset({"hdmv_pgs_subtitle", "pgs"})


def _media_is_bd(media) -> bool:
    """Whether ffprobe streams carry unambiguous Blu-ray markers (lossless audio or PGS)."""
    for s in (media or {}).get("streams") or ():
        if not isinstance(s, dict):
            continue
        kind = str(s.get("codec_type") or "").lower()
        codec = str(s.get("codec_name") or "").lower()
        if kind == "audio":
            if codec in _BD_LOSSLESS_AUDIO or codec.startswith("pcm_"):
                return True
            if codec in {"dts", "dca"}:
                profile = str(s.get("profile") or "").lower()
                if "ma" in re.split(r"[^a-z0-9]+", profile):
                    return True
        elif kind == "subtitle" and codec in _BD_PGS_SUBTITLES:
            return True
    return False


def _names_dvd(item, roots):
    """The file or its release says DVD, which FLAC audio does not turn into a BD."""
    asset = item["asset"] or {}
    if is_dvd_source(item["path"], roots=roots) or is_dvd_source(item.get("relative") or ""):
        return True
    return (
        (asset.get("tier") or "unknown") == "unknown"
        and is_dvd_source(asset.get("release") or "")
        and not has_bd_or_disc_source(item["path"], roots=roots)
    )


def _proves_bd(ctx, ep, media):
    return (
        ep.effective_tier == "unknown"
        and _media_is_bd(media)
        and not _names_dvd(ep.item, ctx.roots)
    )


def _option_tier(item, roots):
    """Source tier of a mapped file: the asset's tier, corrected by BD/WEB evidence.

    Overriding an explicit ``web`` transfer still requires an explicit BD/disc marker so
    WEB tracking rules stay isolated; an ``unknown`` transfer (such as a VCB-Studio or
    Ma10p/FLAC BD pack whose torrent title omits literal ``BDRip``) falls back to the
    full source classifier after explicit checks return unknown.
    """
    path = item["path"]
    asset_tier = (item["asset"] or {}).get("tier") or "unknown"
    rel_text = item.get("relative") or ""
    release_text = (item["asset"] or {}).get("release") or ""
    if _names_dvd(item, roots):
        return "dvd"
    file_source = classify_source_text(path, roots=roots, explicit_only=True)
    if file_source == "unknown" and rel_text:
        file_source = classify_source_text(rel_text, explicit_only=True)
    if file_source == "unknown" and release_text:
        file_source = classify_source_text(release_text, explicit_only=True)
    if asset_tier == "web" and (
        file_source == "bd"
        or has_bd_or_disc_source(path, roots=roots)
        or has_bd_or_disc_source(rel_text)
        or has_bd_or_disc_source(release_text)
    ):
        return "bdrip"
    if asset_tier == "unknown":
        if file_source == "unknown":
            file_source = classify_source_text(path, roots=roots, explicit_only=False)
        if file_source == "unknown" and rel_text:
            file_source = classify_source_text(rel_text, explicit_only=False)
        if file_source == "unknown" and release_text:
            file_source = classify_source_text(release_text, explicit_only=False)
        if file_source in {"bd", "dvd", "web"}:
            return "bdrip" if file_source == "bd" else file_source
    return asset_tier


def _resolved_installed_tier(installed, previous, roots, transfer_meta):
    """Resolve an installed episode's tier, recovering BD/WEB evidence from its
    recorded source path, release group, or transfer title when tier is ``unknown``."""
    tier = str((installed or {}).get("tier") or "unknown").lower()
    if tier != "unknown":
        return tier
    texts = []
    if installed and installed.get("source"):
        texts.append(str(installed["source"]))
    if previous and "source" in previous.keys() and previous["source"]:
        src = str(previous["source"])
        if src not in texts:
            texts.append(src)
    tid = str((installed or {}).get("transfer_id") or "")
    tr = transfer_meta.get(tid) if tid else None
    if tr:
        tr_tier = str(tr.get("tier") or "unknown").lower()
        if tr_tier in {"tv", "dvd", "web", "bdrip", "remux"}:
            return tr_tier
        if tr.get("title"):
            texts.append(str(tr["title"]))
    if any(is_dvd_source(text, roots=roots) for text in texts):
        return "dvd"
    for explicit_only in (True, False):
        for text in texts:
            found = classify_source_text(text, roots=roots, explicit_only=explicit_only)
            if found in {"bd", "dvd", "web"}:
                return "bdrip" if found == "bd" else found
    group = str((installed or {}).get("release_group") or "").strip()
    if group:
        found = classify_source_text(f"[{group}]", explicit_only=False)
        if found in {"bd", "dvd", "web"}:
            return "bdrip" if found == "bd" else found
    return "unknown"


def _qualifies_v2_swap(option, installed, allow_v2, *, roots=()):
    if not allow_v2 or not installed or option.get("reason") == "previous":
        return False
    if str(installed.get("tier") or "").lower() != "web":
        return False
    asset = option.get("asset") or {}
    if str(asset.get("tier") or "").lower() != "web":
        return False
    if (
        has_bd_or_disc_source(option["path"], roots=roots)
        or has_bd_or_disc_source(option["path"].name)
        or has_bd_or_disc_source(option.get("relative") or "")
        or has_bd_or_disc_source(asset.get("release") or "")
    ):
        return False
    inst_rev = max(1, int(installed.get("revision") or 1))
    cand_rev = _option_revision(option)
    if cand_rev <= inst_rev:
        return False
    inst_group = str(installed.get("release_group") or "").strip()
    cand_group = _option_group(option)
    if not inst_group or not cand_group or preferred_name(inst_group) != preferred_name(cand_group):
        return False
    inst_dest = installed.get("dest")
    if not inst_dest or Path(inst_dest).suffix.lower() != option["path"].suffix.lower():
        return False
    if str(option["path"]) == str(installed.get("source") or ""):
        return False
    return True


def _kept_destination(root, prior, key, keys, suffix):
    """A published episode keeps its file name when the naming settings change.

    Otherwise the next plan would publish a second copy under the new name. The name is
    kept only when the published file covered exactly the same episodes.
    """
    previous = prior.get(key)
    if not previous:
        return None
    old = Path(previous["dest"])
    if not old.is_relative_to(root):
        return None
    if previous["covered"] != set(keys):
        return None
    return old.with_suffix(suffix.lower())


def _plan_naming(data_dir, config, collection, root):
    try:
        return show_naming(data_dir, config, collection, root)
    except MediaError:
        # An unusable title is reported on each episode row below.
        return configured_naming(config)


def _publication_history(data_dir, cid):
    """Keep the original span of a merged file even after some episodes move on."""
    with database(data_dir) as db:
        prior = {
            r["target"]: dict(r)
            for r in db.execute("SELECT * FROM published WHERE collection=?", (cid,))
        }
        retired = db.execute(
            """SELECT target, source, dest FROM episode_versions
               WHERE collection=? AND state IN ('superseded','replaced')""",
            (cid,),
        ).fetchall()
    covered = defaultdict(set)
    for row in prior.values():
        covered[row["dest"]].add(row["target"])
    # A source can still feed E02 after E01 was upgraded. Its original E01-E02
    # name belongs to the merged file, never to a new, standalone E02 download.
    current = {(row["source"], row["dest"]) for row in prior.values()}
    for row in retired:
        if (row["source"], row["dest"]) in current:
            covered[row["dest"]].add(row["target"])
    for row in prior.values():
        row["covered"] = covered[row["dest"]]
    return prior, {(row["target"], row["source"]) for row in retired}


def _unknown_tier_transfers(data_dir, installed_versions):
    """Transfer metadata of installed versions whose tier is still unknown."""
    unknown_tids = {
        str(v["transfer_id"])
        for v in installed_versions.values()
        if (v.get("tier") or "unknown") == "unknown" and v.get("transfer_id")
    }
    return _load_transfer_metadata(data_dir, unknown_tids) if unknown_tids else {}


def _without_retired_sources(found, installed_versions, retired):
    # Retiring one episode of a shared source must neither retire its neighbours
    # nor let a still-seeding neighbour bring the old episode back.
    retired = retired - {(k, v.get("source")) for k, v in installed_versions.items()}
    return {
        k: [o for o in opts if (k, str(o["path"])) not in retired]
        for k, opts in found.items()
    }


def _episodes_by_transfer(found, installed_versions):
    """Episodes each download covers here, and each installed download's episodes."""
    transfer_keys = defaultdict(set)
    for k, opts in found.items():
        for o in opts:
            if (o["asset"] or {}).get("transfer_id"):
                transfer_keys[o["asset"]["transfer_id"]].add(k)
    installed_by_transfer = defaultdict(set)
    for k, v in installed_versions.items():
        if v.get("transfer_id"):
            installed_by_transfer[v["transfer_id"]].add(k)
    return transfer_keys, installed_by_transfer


def _ordering_issue(data_dir, root, collection):
    try:
        order_allowed(data_dir, root, collection)
    except MediaError as exc:
        return exc.issue()
    return None


# A WEB and a BD of one film differ by logos and a second of black, not by scenes.
FILM_LENGTH_SLACK = 1.02


@dataclass
class _PlanContext:
    """What one build_plan run decides every episode from."""

    data_dir: object
    config: dict
    collection: dict
    cid: str
    targets: dict
    root: Path
    roots: list
    naming: object
    decisions: dict
    prior: dict
    reported: dict
    installed_versions: dict
    transfer_meta: dict
    swept_episodes: dict
    transfer_keys: dict
    installed_by_transfer: dict
    allow_v2_replace: bool
    sub_meta: dict
    loaded: list
    bundles: dict
    indexed: dict
    audio_index: dict
    ordering_issue: object
    # Downloads of this collection's subscription: transfer id -> from a backup subgroup.
    transfer_roles: dict = field(default_factory=dict)
    listings: dict = field(default_factory=dict)
    siblings: object = None
    film_home: object = None  # folder of the movie this plan publishes
    # Old extras the user keeps although their episodes are replaced: (season, path).
    kept_extras: list = field(default_factory=list)
    arc_plans: dict = field(default_factory=dict)
    all_arc_names: dict = field(default_factory=dict)
    key_arc: dict = field(default_factory=dict)
    # Videos the user left out: transfer -> their names. Their subtitles stay out too.
    ignored_extras: dict = field(default_factory=dict)
    # Subtitles of videos with no episode here yet. They wait instead of going to Other.
    held_subtitles: list = field(default_factory=list)
    _plex_slot_cache: object = None

    def plex_slot_occupants(self):
        """Lazy once-per-plan map: (season, episode) -> [(provider_episode_id, plex_file), ...]."""
        if self._plex_slot_cache is not None:
            return self._plex_slot_cache
        work = self.collection.get("work") or {}
        provider = str(work.get("provider") or "tmdb")
        if work.get("kind") == "movie" or not self.config.get("plex_url") or provider not in ("tmdb", "tvdb"):
            self._plex_slot_cache = {}
            return self._plex_slot_cache
        from .. import plex
        from ..catalog.plex_matches import _build_or_get_index
        from ..readiness import _identities

        try:
            status, works = plex.snapshot(
                self.data_dir, {**self.config, "data_dir": self.data_dir}, with_works=True, cached_only=True
            )
        except Exception:
            self._plex_slot_cache = {}
            return self._plex_slot_cache
        if status.get("state") != "ready" or not works:
            self._plex_slot_cache = {}
            return self._plex_slot_cache
        by_id = _build_or_get_index(status, works)[0]
        plex_works = {
            id(pw): pw
            for ident in _identities(work)
            for pw in by_id.get(("tv", ident), ())
        }
        prefix = provider + ":"
        by_slot: dict[tuple[int, int], list[tuple[str, str]]] = {}
        for pw in plex_works.values():
            ep_parts_root = pw.get("season_ep_parts") or {}
            for guid, pos in (pw.get("episode_ids") or {}).items():
                if not str(guid).startswith(prefix) or not isinstance(pos, (list, tuple)) or len(pos) < 2:
                    continue
                s_num, e_num = int(pos[0]), int(pos[1])
                plex_ep_id = str(guid).split(":", 1)[1]
                ep_parts = (ep_parts_root.get(str(s_num)) or {}).get(str(e_num)) or []
                plex_file = str(ep_parts[0][0]) if ep_parts and ep_parts[0] else ""
                by_slot.setdefault((s_num, e_num), []).append((plex_ep_id, plex_file))
        self._plex_slot_cache = by_slot
        return self._plex_slot_cache

    def replaced_by(self, key, path, dest):
        """Older versions of the episode a BD at ``path`` clears: in this and sibling
        collections (not this very source) and outside the managed folders."""
        if self.siblings is None:
            self.siblings = sibling_collections(self.data_dir, self.collection)
        return [
            r
            for r in plan_episode(
                self.data_dir,
                self.collection,
                key,
                path,
                dest,
                self.siblings,
                self.listings,
            )
            if not (r["own"] and r["source"] == str(path))
        ] + [
            r
            for r in plan_outside(
                self.data_dir, self.collection, key, path, dest, self.listings, root=self.root
            )
            if key != "movie" or self._same_length(path, r["dest"])
        ]

    def _same_length(self, new, old):
        """Another cut of a film can carry the same name. Unreadable files are kept."""
        try:
            lengths = [
                float(probe(Path(p), self.config)["format"]["duration"]) for p in (new, old)
            ]
        except (MediaError, OSError, KeyError, TypeError, ValueError):
            return False
        return min(lengths) > 0 and max(lengths) <= min(lengths) * FILM_LENGTH_SLACK


@dataclass
class _Episode:
    """The one source chosen for a target, and what the plan has decided for it."""

    key: str
    item: dict
    path: Path
    signature: list
    installed: object
    previous: object
    retired: bool
    v2_swap: bool
    item_rev: int
    item_group: str
    # The tier that decides whether this file clears older versions as a BD.
    effective_tier: str
    version_id: str
    # The primary subgroup's release takes the place of a backup subgroup's one.
    group_swap: bool = False
    dest: Path = None
    replaces: list = field(default_factory=list)
    doomed: set = field(default_factory=set)
    doomed_keys: set = field(default_factory=set)


def _installed_identity(installed):
    """Tier, revision and release group of the installed version (or the defaults)."""
    installed = installed or {}
    return (
        installed.get("tier") or "unknown",
        max(1, int(installed.get("revision") or 1)),
        str(installed.get("release_group") or ""),
    )


def _new_row(ctx, key, target, installed):
    installed_id = installed["id"] if installed else legacy_version_id(ctx.cid, key)
    tier, revision, group = _installed_identity(installed)
    return {
        "key": key,
        "title": target.get("title", ""),
        "version_id": installed_id,
        "tier": tier,
        "revision": revision,
        "release_group": group,
        "downloaded": False,
        "subtitle_satisfied": False,
        "subtitle_published": False,
        "waived": is_waived(ctx.decisions, key, version_id=installed_id),
        "published": False,
        "status": "missing",
        "source": None,
        "destination": None,
        "subtitle": None,
        "issues": [],
        "candidates": [],
    }


def _mark_swept(row, by):
    # A BD release took this episode's place; it counts as done here. A download
    # added to this collection later still competes normally.
    row.update(
        downloaded=True,
        published=True,
        subtitle_satisfied=True,
        subtitle_published=True,
        replaced=True,
        replaced_by=by["by_collection"],
        tier=by["tier"] or row["tier"],
        status="replaced",
        covering_transfers=[],
    )


def _contending_options(ctx, options, installed, previous):
    """Narrow the files mapped to an installed episode: a v2 of the installed WEB
    release, or a fresh BD pack, may take its place; otherwise the installed file stays.
    Returns the options and whether they are a v2 swap."""
    if previous and installed and options:
        v2_candidates = [
            o
            for o in options
            # 修正版逐个文件替换；分段的单集要几段一起换，不走这条路。
            if not o.get("segments") and _qualifies_v2_swap(o, installed, ctx.allow_v2_replace, roots=ctx.roots)
        ]
        if v2_candidates:
            return [max(v2_candidates, key=_option_revision)], True
    if previous and len(options) > 1:
        existing = [o for o in options if str(o["path"]) == previous["source"]]
        if existing:
            # A newly downloaded BD pack replaces the installed one when it brings
            # every episode that pack installed. A supplement that only fills gaps
            # keeps the installed version; a source already replaced never returns.
            old_tid = str((installed or {}).get("transfer_id") or "")
            fresh_bd = [
                o
                for o in options
                if o not in existing
                and old_tid
                and (o["asset"] or {}).get("transfer_id") not in ("", None, old_tid)
                and ctx.transfer_keys[o["asset"]["transfer_id"]]
                >= ctx.installed_by_transfer[old_tid]
                and is_bd(_option_tier(o, ctx.roots))
            ]
            options = fresh_bd if len(fresh_bd) == 1 else existing
    return options, False


def _option_transfer(option):
    return str((option.get("asset") or {}).get("transfer_id") or "")


def _primary_replacement(ctx, options, installed):
    """The primary subgroup's WEB download for an episode whose installed version is not
    from the current primary subgroup (a backup one, or the primary before it changed;
    both downloaded by this collection's subscription), or None. A download of the
    installed version's own group is a revision, not a replacement.
    """
    roles = ctx.transfer_roles
    old_tid = str((installed or {}).get("transfer_id") or "")
    if (
        not roles
        or not roles.get(old_tid)
        or str(installed.get("tier") or "").lower() != "web"
    ):
        return None
    picks = [
        o
        for o in options
        if o.get("reason") != "previous"
        and _option_transfer(o) not in ("", old_tid)
        and roles.get(_option_transfer(o)) is False
        and str(o["path"]) != str(installed.get("source") or "")
        and not is_bd(_option_tier(o, ctx.roots))
        and _other_group(_option_group(o), installed.get("release_group"))
    ]
    return max(picks, key=_option_revision) if picks else None


def _other_group(candidate, installed_group):
    """Both groups known and not sharing a member."""
    candidate, installed_group = str(candidate or ""), str(installed_group or "")
    return bool(
        candidate.strip()
        and installed_group.strip()
        and not same_group(candidate, installed_group)
    )


def _prefer_primary(ctx, options):
    """Of an episode's unpublished downloads, the primary subgroup's one wins over the
    backup subgroups' ones instead of asking which to keep."""
    roles = ctx.transfer_roles
    if len(options) < 2 or not roles:
        return options
    primary = [o for o in options if roles.get(_option_transfer(o)) is False]
    backup = [o for o in options if roles.get(_option_transfer(o)) is True]
    if len(primary) == 1 and len(primary) + len(backup) == len(options):
        return primary
    return options


def _library_fallback(root, key, previous):
    # Persist completed state when a user subsequently retires a torrent.
    dest = confined(previous["dest"], [root])
    if not dest.is_file():
        return []
    return [
        {
            "path": dest,
            "keys": [key],
            "relative": dest.name,
            "asset": {},
            "reason": "previous",
            "asset_id": "library:" + key,
        }
    ]


def _measured_length(path, config):
    """实测片长（秒），读不出来时为 0。"""
    try:
        return max(0.0, float((probe(path, config).get("format") or {}).get("duration") or 0))
    except (MediaError, OSError, TypeError, ValueError):
        return 0.0


def _conflict_asset(ctx, option):
    """冲突文件的旁证：目录、文件类别、片长，以及片长对得上的特别篇。"""
    found = {"relative": option["relative"], "asset_id": option["asset_id"]}
    if kind := bonus_kind(option["relative"], ctx.collection["work"]):
        found["kind"] = kind
    if not (duration := _measured_length(option["path"], ctx.config)):
        return found
    found["duration_seconds"] = duration
    specials = [
        t["key"]
        for t in ctx.collection["targets"]
        if t.get("season") == 0 and runtime_matches(duration, t.get("runtime"))
    ]
    # 正片的片长也对得上、又不在特别篇目录里时，特别篇只是凑巧一样长，不提。
    if specials and (
        in_specials_directory(option["relative"])
        or not all(runtime_matches(duration, ctx.targets[k].get("runtime")) for k in option["keys"])
    ):
        found["specials"] = specials[:3]
    return found


def _mark_mapping_conflict(ctx, row, key, options):
    row.update(downloaded=True, status="mapping_conflict")
    row["issues"].append(
        issue(
            "MAPPING_CONFLICT",
            "多个文件对应同一集，请确认或忽略其中一个",
            key=key,
            assets=[_conflict_asset(ctx, o) for o in options],
        )
    )


def _adopt_candidate_version(ctx, row, ep):
    """The chosen file becomes a new version of the episode, with its own decisions."""
    ep.version_id = candidate_version_id(ctx.cid, ep.key, ep.item["asset_id"], ep.path)
    row["version_id"] = ep.version_id
    row["waived"] = is_waived(ctx.decisions, ep.key, version_id=ep.version_id)


def _chosen_episode(ctx, row, key, item, installed, previous, v2_swap, group_swap=False):
    """Resolve the tier, revision and group of the one file chosen for a target and
    record them, with its source, on the row."""
    installed_tier, installed_rev, installed_group = _installed_identity(installed)
    path = item["path"]
    retired = item["reason"] == "previous"
    item_rev = installed_rev if retired else _option_revision(item)
    item_group = installed_group if retired else (_option_group(item) or installed_group)
    asset_tier = (
        ((item["asset"] or {}).get("tier") or "unknown")
        if retired
        else _option_tier(item, ctx.roots)
    )
    effective_installed_tier = (
        _resolved_installed_tier(installed, previous, ctx.roots, ctx.transfer_meta)
        if retired
        else installed_tier
    )
    candidate_tier = (
        effective_installed_tier if retired or asset_tier == "unknown" else asset_tier
    )
    row["tier"] = candidate_tier
    row["revision"] = installed_rev if v2_swap else item_rev
    row["release_group"] = item_group
    row["transfer_id"] = str((item["asset"] or {}).get("transfer_id") or "")
    ep = _Episode(
        key=key,
        item=item,
        path=path,
        signature=stamp(path),
        installed=installed,
        previous=previous,
        retired=retired,
        v2_swap=v2_swap,
        group_swap=group_swap,
        item_rev=item_rev,
        item_group=item_group,
        effective_tier=effective_installed_tier if retired else asset_tier,
        version_id=row["version_id"],
    )
    if (
        installed is not None
        and not retired
        and (tier_rank(candidate_tier) > tier_rank(installed_tier) >= 0 or v2_swap)
    ):
        _adopt_candidate_version(ctx, row, ep)
    row.update(
        downloaded=True,
        source=str(path),
        relative=item["relative"],
        mapping=item["reason"],
        source_identity=token(
            [
                item["asset_id"], str(path), ep.signature,
                *([s["asset_id"], str(s["path"]), stamp(s["path"])] for s in item.get("segments") or ()),
            ]
        ),
    )
    return ep


def _external_audio(row, audio):
    if audio:
        row["external_audio"] = [a["relative"] for a in audio]
        if any(a.get("error") or not a.get("stamp") for a in audio):
            raise MediaError(
                "AUDIO_FILE_UNAVAILABLE",
                "请等待外挂音轨下载完整或检查文件路径",
            )
    return audio


def _episode_destination(ctx, ep, audio):
    previous = ep.previous
    suffix = ".mkv" if audio else ep.path.suffix
    if (
        previous
        and Path(previous["dest"]).suffix.lower() == ".mkv"
        and (ep.retired or previous["source"] == str(ep.path))
    ):
        suffix = ".mkv"
    dest = _kept_destination(ctx.root, ctx.prior, ep.key, ep.item["keys"], suffix)
    if dest is None:
        dest = plex_path(
            ctx.root,
            ctx.collection["work"],
            [ctx.targets[k] for k in ep.item["keys"]],
            suffix,
            ctx.naming,
        )
    if ep.retired:
        dest = Path(previous["dest"])
    elif ep.key != "movie":
        # 从分段换成整集，或者反过来，文件名跟着变。
        dest = movie_parts.named(dest, 1 if ep.item.get("segments") else None)
    return dest


def _plex_renumbered_occupant(ctx, ep):
    """H58：若当前目标集号在 Plex 中对应的已有文件属于另一个单集 ID（改号导致旧号被新内容占用），
    返回冲突说明，禁止仅按旧集号覆盖视频或静默改名。"""
    target = ctx.targets.get(ep.key) or {}
    target_ep_id = str(target.get("provider_episode_id") or "")
    season, episode = target.get("season"), target.get("episode")
    if not target_ep_id or season is None or episode is None:
        return None
    occupants = ctx.plex_slot_occupants().get((int(season), int(episode)))
    if not occupants:
        return None
    for plex_ep_id, plex_file in occupants:
        if plex_ep_id != target_ep_id:
            return {
                "plex_key": ep.key,
                "plex_episode_id": plex_ep_id,
                "target_episode_id": target_ep_id,
                "plex_file": plex_file,
            }
    return None


def _plan_replacement(ctx, row, ep):
    """Old versions this BD clears; one of this collection's own makes it a new version."""
    preserved = {
        _path_key(Path(p))
        for p in (ctx.decisions.get("preserved_files") or ())
        if isinstance(p, str) and p
    }
    # 同一集的其余几段不是旧版本。
    if ep.item.get("segments"):
        segments = [
            named for n, s in enumerate(ep.item["segments"], 2)
            if (named := movie_parts.named(ep.dest, n, s["path"].suffix)).is_file()
            and same_content(s["path"], named)
        ]
    else:
        segments = movie_parts.on_disk(ep.installed, ep.dest) if ep.retired else []
    segments = {_path_key(p) for p in segments}
    ep.replaces = [
        r
        for r in ctx.replaced_by(ep.key, ep.path, ep.dest)
        if not (r.get("dest") and _path_key(Path(r["dest"])) in segments)
        and not (
            preserved
            and (
                (r.get("dest") and _path_key(Path(r["dest"])) in preserved)
                or any(_path_key(Path(p)) in preserved for p in r.get("files") or ())
            )
        )
    ]
    if ep.key == "movie":
        ep.replaces += film_subtitles(ctx.data_dir, ep.replaces, ctx.listings)
    if not ep.retired and any(r["own"] for r in ep.replaces):
        _adopt_candidate_version(ctx, row, ep)
    ep.doomed = {p for r in ep.replaces for p in r["files"]}
    ep.doomed_keys = {_path_key(Path(p)) for p in ep.doomed}
    _plan_chosen_replacement(ctx, row, ep)
    _plan_chosen_files(ctx, row, ep)


def _plan_chosen_files(ctx, row, ep):
    """Clear the other files of this episode the user picked in the preview (see
    ``conflicts.library_files``). As above, the choice names both files."""
    picked = (ctx.decisions.get("replace_files") or {}).get(row["source_identity"]) or {}
    if not picked or ep.retired:
        return
    for name, identity in sorted(picked.items()):
        path = Path(name)
        if name in ep.doomed or path == ep.dest or not path.is_file() or token(stamp(path)) != identity:
            continue
        held = external_keys(path.name, ctx.collection, path.parent.name)
        groups, _ = plan_occupant(
            ctx.data_dir, ctx.collection, ep.key, list(ctx.targets), path, ctx.listings
        )
        for group in groups:
            # The whole file goes, so every episode in it has to come again.
            group["sharing"] = sorted({*group["sharing"], *held})
        if any(g["own"] for g in groups):
            _adopt_candidate_version(ctx, row, ep)
        ep.replaces = [*(ep.replaces or ()), *groups]
    ep.doomed = {p for r in ep.replaces or () for p in r["files"]}
    ep.doomed_keys = {_path_key(Path(p)) for p in ep.doomed}


def _plan_chosen_replacement(ctx, row, ep):
    """Clear the file on this episode's path when the user picked the download over it.
    The choice names both files, so it lapses as soon as either of them changes."""
    seen = (ctx.decisions.get("replace_existing") or {}).get(row["source_identity"])
    if (
        not seen
        or ep.retired
        or not ep.dest.is_file()
        or _path_key(ep.dest) in ep.doomed_keys
        or seen != token(stamp(ep.dest))
    ):
        return
    groups, _ = plan_occupant(
        ctx.data_dir, ctx.collection, ep.key, ep.item["keys"], ep.dest, ctx.listings
    )
    if any(g["own"] for g in groups):
        _adopt_candidate_version(ctx, row, ep)
    ep.replaces = [*ep.replaces, *groups]
    ep.doomed = {p for r in ep.replaces for p in r["files"]}
    ep.doomed_keys = {_path_key(Path(p)) for p in ep.doomed}


def _plan_group_swap(ctx, row, ep):
    """The primary subgroup's release replaces another subgroup's installed episode:
    only that version of this collection goes, with its subtitles. A file changed by
    hand stays, and so does that version."""
    old_id = str(ep.installed.get("id") or "")
    ep.replaces = [
        r
        for r in plan_episode(
            ctx.data_dir,
            ctx.collection,
            ep.key,
            ep.path,
            ep.dest,
            {ctx.cid},
            ctx.listings,
        )
        if r["own"] and r["version"] == old_id
    ]
    old_dest = Path(str(ep.installed.get("dest") or ""))
    if (
        not ep.replaces
        and str(old_dest) not in ("", ".")
        and old_dest.is_file()
        # The same bytes already on the same path: only the ledger changes.
        and not (old_dest == ep.dest and same_content(ep.path, old_dest))
    ):
        raise MediaError(
            "GROUP_SWAP_BLOCKED",
            "其他字幕组的版本在媒体库里被改动过，没有自动换成主字幕组的版本",
        )
    _adopt_candidate_version(ctx, row, ep)
    row["replacing_backup"] = True
    ep.doomed = {p for r in ep.replaces for p in r["files"]}
    ep.doomed_keys = {_path_key(Path(p)) for p in ep.doomed}


def _treat_as_bd(ctx, row, ep):
    """The streams prove a BD after all, so it clears older versions too."""
    ep.effective_tier = "bdrip"
    row["tier"] = "bdrip"
    _plan_replacement(ctx, row, ep)


def _publishes_as_mux(ctx, ep, audio):
    """Whether the video is (re)built as an MKV with its external audio."""
    if audio:
        return True
    if ep.previous and not any(r["own"] for r in ep.replaces):
        with database(ctx.data_dir) as db:
            return (
                db.execute(
                    "SELECT 1 FROM episode_mux WHERE dest=? LIMIT 1",
                    (_path_key(ep.dest),),
                ).fetchone()
                is not None
            )
    return False


def _prior_video(ep):
    # A BD replacement job retires the old release after the new MKV is installed.
    if ep.previous and ep.previous["dest"] not in ep.doomed:
        old = Path(ep.previous["dest"])
        if old != ep.dest and old.with_suffix(".mkv") == ep.dest:
            return {
                "path": str(old),
                "stamp": stamp(old) if old.exists() else None,
            }
    return None


def _check_mux_destination(ctx, row, ep, audio, prior_video):
    _validate_destination(ep.dest, ctx.root)
    if ep.dest.exists() and _path_key(ep.dest) not in ep.doomed_keys:
        try:
            with database(ctx.data_dir) as db:
                summary = mux_status(db, ctx.cid, ep.path, ep.dest, audio)
        except MediaError as exc:
            if exc.code == "TARGET_CONFLICT":
                _mark_conflict(row, ep)
            raise
        if summary:
            row["audio_mux"] = summary
            row["published"] = not prior_video
    elif not audio:
        raise MediaError("AUDIO_FILE_UNAVAILABLE", "需要原有外挂音轨才能重新生成视频")


def _mark_conflict(row, ep):
    """Another file stands on this episode's path: the user picks which one stays."""
    if not ep.retired and ep.dest.is_file() and not ep.dest.is_symlink():
        row["conflict"] = token(stamp(ep.dest))


def _probe_if_available(path, config):
    try:
        return probe(path, config)
    except MediaError as exc:
        if exc.code != "PROBE_UNAVAILABLE":
            raise
    return None


def _check_existing_destination(ctx, row, ep):
    """An existing destination is this file already, the installed v1 of a v2 swap, a
    file this plan clears, or a conflict. Returns whether a v2 swap is needed and the
    streams probed on the way (if any)."""
    if same_content(ep.path, ep.dest):
        row["published"] = True
        return False, None
    if (
        ep.v2_swap
        and ep.installed
        and Path(ep.installed["dest"]).resolve() == ep.dest.resolve()
    ):
        row["published"] = True
        return True, None
    media = None
    if _path_key(ep.dest) not in ep.doomed_keys:
        if not ep.retired and ep.effective_tier == "unknown":
            media = _probe_if_available(ep.path, ctx.config)
            if media is not None and _proves_bd(ctx, ep, media):
                _treat_as_bd(ctx, row, ep)
        if _path_key(ep.dest) not in ep.doomed_keys:
            _mark_conflict(row, ep)
            raise MediaError("TARGET_CONFLICT", "目标文件已存在且内容不同")
    return False, media


def _reject_external_segments(row, ep):
    if ep.path.suffix.lower() == ".mkv":
        from .matroska import alternate_segments, external_segments

        linked = external_segments(str(ep.path), tuple(ep.signature))
        spare = set(alternate_segments(str(ep.path), tuple(ep.signature))) if linked else set()
        if linked:
            row["dependencies"] = [
                {"kind": "matroska_segment", "uid": uid, **({"optional": True} if uid in spare else {})}
                for uid in linked
            ]
        # 默认章节版本都在这个文件里就能完整播放；只有备选版本缺片段时提示，不拦。
        if set(linked) - spare:
            raise MediaError(
                "EXTERNAL_SEGMENTS",
                "该 MKV 引用了外部片段，需保留原包结构并人工核对",
            )


def _verified_mkv(ctx, row, ep):
    """Reuse only immutable probe results. Sidecars and subtitle selection stay live."""
    previous = ctx.reported.get(ep.key)
    if (
        ep.path.suffix.lower() != ".mkv"
        or not previous
        or previous.get("status") != "published"
        or not previous.get("published")
        or previous.get("issues")
        or previous.get("dependencies")
        or previous.get("source_identity") != row["source_identity"]
        or previous.get("source") != str(ep.path)
        or previous.get("version_id") != ep.version_id
        or previous.get("tier") != ep.effective_tier
        or "duration_seconds" not in previous
        or not isinstance(previous.get("candidates"), list)
    ):
        return None
    return {
        "format": {"duration": previous["duration_seconds"]},
        "embedded": [dict(o) for o in previous["candidates"] if o.get("source") == "embedded"],
    }


class _Subtitles(NamedTuple):
    options: list
    chosen: object
    assumption: str
    implicit_web_sub: bool


_TEXT_TRACKS = {"ass", "ssa", "subrip", "srt", "webvtt", "mov_text"}


def _read_unlabelled_tracks(ctx, ep, media, options):
    """An embedded track without a title says neither which script it is in nor whether it
    is the dialogue. Read some of it, but only while nothing else can be used."""
    unknown = [
        o
        for o in options
        if o["source"] == "embedded"
        and o["purpose"] == "unknown"
        and o["language"] in ("zh", "und")
        and o.get("format") in _TEXT_TRACKS
    ]
    if not unknown or any(allowed(o, {}) for o in options):
        return
    try:
        lines = sample_tracks(
            ep.path,
            [int(o["id"].removeprefix("track:")) for o in unknown],
            media.get("format", {}).get("duration"),
            ctx.config,
        )
    except (MediaError, OSError, ValueError):
        return
    for option in unknown:
        read = lines.get(int(option["id"].removeprefix("track:")), [])
        found = text_language(read)
        if read:
            # Not enough to decide by itself, but enough for the user to.
            option["preview"] = read[:3]
        if found != "und":
            if option["language"] == "und":
                # 播放器只看封装标记，不读对白。没写语言的轨 Plex 会当成英语或未知。
                option["player_note"] = (
                    f"内封轨 {option['id'].removeprefix('track:')} 的封装没有标明中文，"
                    "Plex 可能显示成别的语言。对白内容不受影响，播放时选这条轨即可"
                )
            option.update(
                language=found, language_source="content", purpose="dialogue", preview=read[:3]
            )


def _subtitle_candidates(ctx, ep, media, source_identity):
    key_arc = ctx.key_arc.get(ep.key)
    with database(ctx.data_dir) if ep.retired else nullcontext() as provenance:
        options = _collect_candidates(
            ep.key,
            ep.path,
            ep.item["asset"],
            media,
            [*ctx.loaded, *ctx.bundles.get(ep.path, [])],
            [*ctx.roots, ctx.root],
            ctx.decisions,
            ctx.collection,
            ctx.indexed.get(ep.path),
            provenance,
            version_id=ep.version_id,
            source_identity=source_identity,
            arc_names=(key_arc,) if key_arc else (),
            all_arc_names=ctx.all_arc_names,
        )
    _read_unlabelled_tracks(ctx, ep, media, options)
    names = titles_of(ctx.collection["work"])
    known = settled_languages([*ctx.loaded, *options], ctx.decisions)
    written = _written_languages(ep, options)
    for item in options:
        item.update(edition(item.get("label", ""), names))
        spoken = known.get(item.get("sha256")) or written.get(item.get("sha256"))
        if spoken and item["language"] in ("und", "zh") and spoken != item["language"]:
            # The same file was imported before and its language settled then.
            item.update(language=spoken, language_source="inherited")
            if item["purpose"] == "unknown":
                item["purpose"] = "dialogue"
        if item.get("path"):
            item["written_as"] = written_suffix(item, chosen=True)
    if ctx.decisions.get("skip_sidecars"):
        selected = chosen_subtitle_id(ctx.decisions, ep.key, version_id=ep.version_id)
        for item in _beside_embedded(options):
            if item["id"] != selected:
                item.update(trusted=False, needs_assignment=True, skipped=True)
    return options


def _written_languages(ep, options):
    """成品旁边已经写成中文的字幕：``{内容: 语言}``。同一份内容在候选里没标语言时沿用它，
    不再另写一份 ``.und``。"""
    unsaid = {o.get("sha256") for o in options if o.get("path") and o["language"] == "und"} - {None}
    dest = (ep.installed or {}).get("dest")
    found = {}
    for path in beside(dest) if unsaid and dest else ():
        spoken = language(path.name)
        if spoken.startswith("zh") and path.suffix.lower() in TEXT:
            try:
                content = hashlib.sha256(path.read_bytes()).hexdigest()
            except OSError:
                continue
            if content in unsaid:
                found[content] = spoken
    return found


def _beside_embedded(options):
    """Subtitles of the release in a language the video already carries as a track."""
    embedded = [
        o for o in options if o["source"] == "embedded" and o["purpose"] != "partial"
    ]
    return [
        o
        for o in options
        if o["source"] in {"sidecar", "bundled"}
        and o["language"] != "und"
        and not o.get("invalid")
        and any(e["language"] == o["language"] and not other_edition(e, o) for e in embedded)
    ]


def _shown_name(option):
    """A subtitle the library wrote goes by the name it has in the media folder; what it was
    called in its pack no longer exists on disk."""
    return option.get("written") or option.get("label") or ""


def _listed_candidates(ctx, ep, options, chosen):
    """The options as shown. Files with the same content and language point at one of them
    (``same_as``), which lists every place that holds it (``copies``)."""
    listed = [
        {**{k: v for k, v in o.items() if k not in _INTERNAL}, "label": _shown_name(o)}
        for o in options
    ]
    records = Path(ctx.data_dir) / "media" / "subtitles"

    def place(item):
        path = Path(item["path"])
        kind = (
            "record"
            if path.is_relative_to(records)
            else "library"
            if path.is_relative_to(ctx.root)
            else "download"
        )
        label = path.name if kind == "library" else item.get("label") or path.name
        return {"kind": kind, "label": label, "path": str(path)}

    groups = defaultdict(list)
    for option, shown in zip(options, listed, strict=True):
        if option.get("path") and option.get("sha256"):
            groups[option["sha256"], option["language"]].append((option, shown))
    for (content, _language), members in groups.items():
        lead = min(
            members,
            key=lambda m: (
                not (chosen and m[0]["id"] == chosen["id"]),
                bool(m[0].get("needs_assignment")),
            ),
        )
        copies = [place(option) for option, _shown in members]
        # Records of the same file that are not offered again, such as an earlier confirmation.
        for item in ctx.loaded:
            if (
                item.get("sha256") == content
                and item.get("path")
                and item.get("reviewed_for", item.get("key")) in (None, ep.key)
                and (copy := place(item)) not in copies
            ):
                copies.append(copy)
        lead[1]["copies"] = copies
        for _option, shown in members:
            if shown is not lead[1]:
                shown["same_as"] = lead[1]["id"]
    return listed


def _edition(option):
    """The dub and region a subtitle names for itself."""
    return {k: option[k] for k in ("dub", "region") if option.get(k)}


def _local_simplified(options):
    return any(
        o["source"] in {"embedded", "sidecar", "bundled"}
        and o.get("trusted")
        and o.get("language") == "zh-Hans"
        and allowed(o, {})
        and not o.get("needs_assignment")
        for o in options
    )


def _keeps_hardsub(ctx, ep):
    """Whether the library file still is the video whose burned-in subtitle was confirmed.

    Once the download is cleaned up the plan falls back to the library file, which has a
    path and an asset of its own, so the confirmed identity no longer matches by itself.
    """
    if not ep.retired:
        return False
    installed = ep.installed or {}
    confirmed = hardsub_file(ctx.decisions, ep.key, version_id=ep.version_id)
    if confirmed in stamp_tokens(ep.path):
        return True
    if confirmed:
        # A copy or a remux: the confirmed source is the one it was published from, and
        # the library file has not been touched since.
        if confirmed != installed.get("source_stamp"):
            return False
        with database(ctx.data_dir) as db:
            return owns_file(db, ep.path)
    # Confirmed before the file itself was recorded. A hard link has the identity of its
    # source, so the confirmed token can be derived again; a copy has to be confirmed anew.
    source, transfer = Path(installed.get("source") or ""), installed.get("transfer_id")
    if not transfer or not source.name:
        return False
    names = ("/".join(source.parts[i:]) for i in range(1, len(source.parts)))
    return is_hardsub_confirmed(
        ctx.decisions,
        ep.key,
        {token([f"{transfer}:{name}", str(source), ep.signature]) for name in names},
        version_id=ep.version_id,
    )


# Candidate fields only planning needs.
_INTERNAL = {"path", "tail", "closing", "cues", "past_end", "unshown", "encoding", "written"}


def _past_the_end(options):
    """本来可以直接用、只因为片外还有几条而等人核对的中文字幕。"""
    found = [
        o for o in options
        if o.get("past_end")
        and not o.get("invalid")
        and not o.get("title_conflict")
        and o["purpose"] != "partial"
        and o["language"].startswith("zh")
        and o["source"] in {"embedded", "sidecar", "bundled"}
    ]
    order = {"zh-Hans": 0, "zh-Hant": 1}
    return min(found, key=lambda o: order.get(o["language"], 2), default=None)


def _plan_subtitles(ctx, row, ep, media):
    """Choose the episode's subtitle and record on the row whether it is satisfied."""
    options = _subtitle_candidates(ctx, ep, media, row["source_identity"])
    row["duration_seconds"] = media.get("format", {}).get("duration")
    chosen = _select(
        options,
        ep.key,
        ctx.decisions,
        ctx.collection.get("policy") or {},
        version_id=ep.version_id,
    )
    row["candidates"] = _listed_candidates(ctx, ep, options, chosen)
    if beside := [o for o in _beside_embedded(options) if o.get("trusted") or o.get("skipped")]:
        row["sidecars"] = [
            {
                "label": _shown_name(o),
                "language": o["language"],
                "format": o.get("format"),
                "end": o.get("end"),
                "embedded": next(
                    e["label"]
                    for e in options
                    if e["source"] == "embedded" and e["language"] == o["language"]
                ),
            }
            for o in beside
        ]
    # A manual burned-in subtitle decision belongs to the inspected video
    # version. Accept both current and legacy (device-numbered) identities.
    legacy_source_identity = token(
        [ep.item["asset_id"], str(ep.path), legacy_stamp(ep.path)]
    )
    hard_confirmed = is_hardsub_confirmed(
        ctx.decisions,
        ep.key,
        {row["source_identity"], legacy_source_identity},
        version_id=ep.version_id,
    ) or _keeps_hardsub(ctx, ep)
    assumption = (
        ctx.collection.get("subtitle_assumption")
        or ctx.decisions.get("web_subtitle_assumption")
        or ctx.sub_meta.get("subtitle_assumption")
        or ("hardsub_zh_hans" if ctx.collection.get("kind") == "tracking" else "detect")
    )
    implicit_web_sub = row["tier"] == "web" and assumption != "detect"
    row["subtitle_satisfied"] = bool(chosen or hard_confirmed or implicit_web_sub)
    if implicit_web_sub and not chosen and not hard_confirmed:
        row["subtitle_assumed"] = assumption
        row["subtitle_assumption"] = assumption
    row["local_simplified"] = _local_simplified(options)
    row["subtitle_published"] = bool(
        row["published"]
        and (
            hard_confirmed
            or implicit_web_sub
            or chosen
            and chosen["source"] == "embedded"
        )
    )
    if chosen:
        row["subtitle"] = next(c for c in row["candidates"] if c["id"] == chosen["id"])
        explicit = chosen_subtitle_id(ctx.decisions, ep.key, version_id=ep.version_id)
        if not explicit and any(
            other_edition(o, chosen) or _edition(chosen) and not _edition(o)
            for o in options
            if o["language"] == chosen["language"]
            and allowed(o, ctx.collection.get("policy") or {})
            and o.get("trusted")
            and not o.get("needs_assignment")
        ):
            row["subtitle_open"] = True
    elif not row["subtitle_satisfied"] and not row["waived"] and any(
        not o.get("invalid")
        and o["purpose"] != "partial"
        and (o["language"] == "und" or o["language"].startswith("zh"))
        for o in options
    ):
        row["subtitle_pending"] = True
        if beyond := _past_the_end(options):
            row["subtitle_review"] = {
                "id": beyond["id"], "label": _shown_name(beyond), "reason": beyond["warning"]
            }
    return _Subtitles(options, chosen, assumption, implicit_web_sub)


def _v2_swap(ctx, row, ep, subs):
    from .supersede import has_published_sidecars

    with database(ctx.data_dir) as db:
        if has_published_sidecars(db, ep.dest, ep.installed["id"]):
            raise MediaError(
                "SUPERSEDE_SIDECAR_UNSUPPORTED",
                "该集存在已入库外挂字幕，受限版 v2 洗集暂不支持替换以避免字幕错配",
            )
    row["status"] = "ready"
    row["pending_swap"] = True
    row["candidate_revision"] = ep.item_rev
    _, installed_rev, installed_group = _installed_identity(ep.installed)
    return {
        "key": ep.key,
        "from_version": ep.installed["id"],
        "to_version": ep.version_id,
        "old_tier": "web",
        "new_tier": "web",
        "old_revision": installed_rev,
        "new_revision": ep.item_rev,
        "old_group": installed_group,
        "new_group": ep.item_group,
        "source": str(ep.path),
        "destination": str(ep.dest),
        "stamp": ep.signature,
        "transfer_id": str((ep.item["asset"] or {}).get("transfer_id") or ""),
        "subtitle_snapshot": {
            "assumption": subs.assumption if subs.implicit_web_sub else "",
            "satisfied": row["subtitle_satisfied"],
        },
    }


def _plan_companions(ctx, row, ep, subs):
    """Sidecar subtitles published next to the video; an old one of our own may be
    replaced only when the user explicitly chose the new subtitle."""
    chosen = subs.chosen
    companions = sidecar_files(ep.dest, ep.key, subs.options, chosen)
    if ep.retired:
        if (
            chosen
            and chosen.get("path")
            and Path(chosen["path"]).is_relative_to(ctx.root)
        ):
            row["subtitle_published"] = True
        companions = [
            f for f in companions if not Path(f["source"]).is_relative_to(ctx.root)
        ]
    explicit_sub = bool(
        chosen_subtitle_id(ctx.decisions, ep.key, version_id=ep.version_id)
    )
    # The user picked another subtitle than the ones that came with the video and saw what
    # it replaces: an old one of the same language goes, unless both were to stay.
    old = None
    if explicit_sub and chosen and chosen.get("path"):
        if chosen["source"] not in {"sidecar", "bundled"}:
            old = old_subtitles(ctx.decisions, ep.key, chosen["id"])
    if old == "replace":
        older = {
            o["path"]
            for o in subs.options
            # 池里按内容存放：另一个来源的同一份内容就是选中的这个文件，不算旧件。
            if o.get("path") and o["path"] != chosen["path"] and o.get("purpose") != "partial"
            and same_language(o.get("language"), Path(o["path"]).name, chosen["language"])
            and not other_edition(o, chosen)
        }
        companions = [f for f in companions if f["source"] not in older]
    writes, conflicts = [], []
    for entry in companions:
        side, sub = Path(entry["destination"]), Path(entry["source"])
        is_chosen = bool(chosen and chosen.get("path") == str(sub))
        kept = False
        if (
            is_chosen and old and side.exists() and not same_content(sub, side)
            and (old == "keep" or _holds_other_edition(ctx, side, chosen))
        ):
            # Both editions stay: the new one takes the place of an additional edition.
            side = side.parent / "Subtitles" / (
                f"{ep.dest.stem}.{token(chosen['id'])[:8]}{side.name[len(ep.dest.stem):]}"
            )
            entry["destination"] = str(side)
        if (
            side.exists()
            and not same_content(sub, side)
            and _path_key(side) not in ep.doomed_keys
        ):
            if explicit_sub and is_chosen and subtitle_owned(ctx.data_dir, side):
                entry["replace_owned"] = True
            else:
                option = next(o for o in subs.options if o.get("path") == str(sub))
                conflict = _subtitle_conflict(ctx, side, sub, option)
                choice = subtitle_choice(ctx.decisions, conflict)
                if choice == "replace_subtitle":
                    entry.update(
                        replace_owned=True, replace_identity=conflict["existing_identity"]
                    )
                elif choice == "keep_subtitle":
                    kept = True
                else:
                    conflicts.append(conflict)
        if is_chosen:
            row["subtitle_published"] = (
                row["published"]
                and side.is_file()
                and _path_key(side) not in ep.doomed_keys
                and not entry.get("replace_owned")
                and all(c["path"] != str(side) for c in conflicts)
            )
            copies = row["subtitle"].get("copies")
            if row["subtitle_published"] and copies and all(c["path"] != str(side) for c in copies):
                copies.append({"kind": "library", "label": side.name, "path": str(side)})
        if not kept:
            writes.append(entry)
    if conflicts:
        row["subtitle_conflicts"] = conflicts
        raise MediaError("TARGET_CONFLICT", "媒体库已有其他版本的同名字幕")
    if old == "replace":
        _plan_superseded(ctx, row, ep, chosen, writes)
    return writes


def _plan_superseded(ctx, row, ep, chosen, writes):
    """Our own older subtitles of the same language, under any name, go once the new one
    has been written and compared."""
    entry = next((f for f in writes if f["source"] == str(chosen["path"])), None)
    if entry is None:
        return
    with database(ctx.data_dir) as db:
        old = superseded(
            db,
            ep.dest,
            chosen["language"],
            [f["destination"] for f in writes],
            chosen,
            titles_of(ctx.collection["work"]),
        )
    old = [o for o in old if _path_key(Path(o["path"])) not in ep.doomed_keys]
    if old:
        entry["supersedes"] = old
        row["subtitle_replaces"] = [o["path"] for o in old]


def _holds_other_edition(ctx, side, chosen):
    """Our own subtitle on this path was made for another dub or region than the chosen one."""
    with database(ctx.data_dir) as db:
        names = titles_of(ctx.collection["work"])
        return other_edition(written_edition(db, side, names), chosen)


def _subtitle_conflict(ctx, side, sub, option):
    """What stands on a subtitle's path and what would take its place, for the user to
    pick one. The choice names both files, so it lapses as soon as either changes."""
    existing = describe_subtitle(side, side.name)
    incoming = describe_subtitle(sub, str(option.get("label") or sub.name))
    incoming["language"] = option.get("language") or incoming["language"]
    problem = existing.get("problem")
    return {
        "path": str(side),
        "source_identity": token(stamp(sub)),
        "existing_identity": token(stamp(side)),
        "existing": {**existing, "managed": subtitle_owned(ctx.data_dir, side)},
        "incoming": incoming,
        "keep_blocked": f"现有字幕不能用：{problem}" if problem else None,
    }


def _video_file(row, ep, audio, mux, prior_video):
    return {
        "key": ep.key,
        "kind": "video",
        "source": str(ep.path),
        "destination": str(ep.dest),
        "stamp": ep.signature,
        "tier": row["tier"],
        "revision": ep.item_rev,
        "release_group": ep.item_group,
        "transfer_id": str((ep.item["asset"] or {}).get("transfer_id") or ""),
        "version_id": ep.version_id,
        **(
            {
                "audio": audio,
                "mode": "existing" if row["published"] else "mux",
            }
            if mux
            else {}
        ),
        **({"prior_video": prior_video} if prior_video else {}),
        **({"replaces": ep.replaces} if ep.replaces else {}),
    }


def _plan_chosen_episode(ctx, row, ep, files, swaps):
    """Plan publishing the chosen file: destination, old versions a BD clears, audio
    mux, subtitles and sidecars. Raises MediaError/OSError when it cannot go ahead."""
    audio = _external_audio(row, ctx.audio_index.get(ep.path, []))
    ep.dest = _episode_destination(ctx, ep, audio)
    row["destination"] = str(ep.dest)
    if ep.item.get("broken"):
        raise MediaError(
            "EPISODE_PART_MISSING", "这一集分成几个文件，还有一段没有下载好或没有指定，补齐后再入库"
        )
    # H58：旧集号在 Plex 中被另一个单集 ID 占用时，无论 WEB/BD 均禁止按旧号覆盖或静默改名。
    renum_conflict = _plex_renumbered_occupant(ctx, ep)
    if renum_conflict is not None:
        ep.replaces = []
        ep.doomed = set()
        ep.doomed_keys = set()
        _mark_conflict(row, ep)
        raise MediaError(
            "EPISODE_ID_CONFLICT",
            f"旧集号 {ep.key} 现有文件在 Plex 中对应单集 ID {renum_conflict['plex_episode_id']}，"
            f"与当前目标 {ep.key}（单集 ID {renum_conflict['target_episode_id']}）不同；"
            "请先确认映射，禁止按旧集号覆盖视频或静默改名",
        )
    # A BD clears every older version of this episode, including old files that
    # were put in its season folder by hand or by another tool. A new download
    # counts only on its own evidence (an unmarked file never inherits "BD"); a
    # BD already in place counts on its recorded tier / source evidence.
    if is_bd(ep.effective_tier):
        _plan_replacement(ctx, row, ep)
    else:
        if ep.group_swap:
            _plan_group_swap(ctx, row, ep)
        _plan_chosen_replacement(ctx, row, ep)
        _plan_chosen_files(ctx, row, ep)
    mux = _publishes_as_mux(ctx, ep, audio)
    prior_video = _prior_video(ep) if mux else None
    need_v2_swap, media = False, None
    if mux:
        _check_mux_destination(ctx, row, ep, audio, prior_video)
    elif ep.dest.exists():
        need_v2_swap, media = _check_existing_destination(ctx, row, ep)
    verified = _verified_mkv(ctx, row, ep) if media is None else None
    if verified is None:
        if media is None:
            media = probe(ep.path, ctx.config)
        if _proves_bd(ctx, ep, media):
            _treat_as_bd(ctx, row, ep)
        _reject_external_segments(row, ep)
    else:
        media = verified
    silent = (
        audio_tracks.unmarked(media["streams"])
        if "streams" in media
        else (ctx.reported.get(ep.key) or {}).get("audio_unmarked")
    )
    if silent:
        row["audio_unmarked"] = silent
    subs = _plan_subtitles(ctx, row, ep, media)
    if stamp(ep.path) != ep.signature:
        raise MediaError("SOURCE_CHANGED", "核验期间源文件已变化")
    title_conflicts = [o for o in subs.options if o.get("title_conflict")]
    if (
        title_conflicts
        and not chosen_subtitle_id(ctx.decisions, ep.key, version_id=ep.version_id)
        and not is_waived(ctx.decisions, ep.key, version_id=ep.version_id)
    ):
        bad = title_conflicts[0]
        row["status"] = "subtitle_title_conflict"
        row["issues"].append(
            issue(
                "SUBTITLE_TITLE_CONFLICT",
                bad["title_conflict"],
                key=ep.key,
                relative=bad["label"],
            )
        )
        return
    if not row["subtitle_satisfied"] and any(r.get("subtitle") for r in ep.replaces or ()):
        # The old subtitle may be the only one in Chinese: it stays with the new film.
        ep.replaces = [r for r in ep.replaces if not r.get("subtitle")]
        ep.doomed = {p for r in ep.replaces for p in r["files"]}
        ep.doomed_keys = {_path_key(Path(p)) for p in ep.doomed}
    if ctx.ordering_issue:
        raise MediaError(ctx.ordering_issue["code"], ctx.ordering_issue["message"])
    if need_v2_swap:
        swaps.append(_v2_swap(ctx, row, ep, subs))
        return
    parts = movie_parts.stored(ctx.decisions, ep.dest) if row["published"] else []
    if not parts and ep.retired and ep.key != "movie":
        parts = movie_parts.on_disk(ep.installed, ep.dest)
    if ep.item.get("segments"):
        files.extend(_plan_companions(ctx, row, ep, subs))
        files.extend(movie_parts.plan_segments(ctx, row, ep))
    elif parts:
        _plan_parts(ctx, row, parts)
    else:
        files.extend(_plan_companions(ctx, row, ep, subs))
    row["status"] = "published" if row["published"] else "ready"
    files.append(_video_file(row, ep, audio, mux, prior_video))
    if parts:
        files[-1]["parts"] = movie_parts.companions(parts)


def _plan_parts(ctx, row, parts):
    """分段的成品：每段都有中文字幕才算齐。整片的字幕对不上单独一段，不自动写入。"""
    confirmed = row["key"] != "movie" and row["subtitle_satisfied"] and not row["subtitle"]
    gone = [p.name for p in parts if not p.is_file()]
    if gone:
        raise MediaError("MOVIE_PART_MISSING", "分段的成品少了一段：" + "、".join(gone))
    row["parts"] = [
        {k: found[k] for k in ("name", "duration", "satisfied")}
        for found in (movie_parts.describe(p, ctx.config) for p in parts)
    ]
    done = confirmed or all(p["satisfied"] for p in row["parts"])
    row["subtitle_satisfied"] = row["subtitle_published"] = done


def _plan_target(ctx, key, target, options, files, swaps):
    """Plan one target of the collection; returns its report row."""
    installed = ctx.installed_versions.get(key)
    row = _new_row(ctx, key, target, installed)
    if key in ctx.swept_episodes and key not in ctx.installed_versions and not options:
        _mark_swept(row, ctx.swept_episodes[key])
        return row
    row["covering_transfers"] = sorted(
        {
            item["asset"]["transfer_id"]
            for item in options
            if item["asset"].get("transfer_id")
        }
    )
    previous = ctx.prior.get(key)
    primary = _primary_replacement(ctx, options, installed) if previous else None
    if primary is not None:
        options, v2_swap, group_swap = [primary], False, True
    else:
        options, v2_swap = _contending_options(ctx, options, installed, previous)
        group_swap = False
        if not previous:
            options = _prefer_primary(ctx, options)
    if previous and options and all(o.get("broken") for o in options):
        options = []  # 下载源不全了，成品还在。
    if previous and not options:
        options = _library_fallback(ctx.root, key, previous)
    if not options:
        return row
    if len(options) > 1:
        _mark_mapping_conflict(ctx, row, key, options)
        return row
    ep = _chosen_episode(
        ctx, row, key, options[0], installed, previous, v2_swap, group_swap
    )
    try:
        _plan_chosen_episode(ctx, row, ep, files, swaps)
    except (MediaError, OSError) as exc:
        error = (
            exc
            if isinstance(exc, MediaError)
            else MediaError("FILE_UNAVAILABLE", "源文件或目标目录不可读")
        )
        row["status"] = error.code.lower()
        row["issues"].append(error.issue(key=key))
    return row


def _drop_blocked_files(rows, files):
    # A merged MKV and its sidecars must represent one complete, approved unit.
    blocked = {
        r["source"]
        for r in rows
        if r["source"] and r["status"] not in ("ready", "published")
    }
    return [
        f
        for f in files
        if not any(r["key"] == f["key"] and r["source"] in blocked for r in rows)
    ]


def _settle_replaces(files, rows):
    """An old file holding several episodes goes only when this plan brings all of
    them. Returns the old versions each episode still replaces."""
    if not any(f.get("replaces") for f in files):
        return {}
    videos = [f for f in files if f["kind"] == "video"]
    video_keys = {f["key"] for f in videos}
    # A missing download can fall back to the very file another episode would
    # retire. Keep its sidecars too. A new video may still take over the same name.
    in_use = {_path_key(Path(f["source"])) for f in videos}
    in_use.update(
        _path_key(Path(row["destination"]))
        for row in rows if row["published"] and row["destination"]
    )
    for f in files:
        if f.get("replaces"):
            f["replaces"] = [
                r for r in f["replaces"]
                if set(r["sharing"]) <= video_keys and _path_key(Path(r["dest"])) not in in_use
            ]
            if not f["replaces"]:
                del f["replaces"]
    replacing = {f["key"]: f["replaces"] for f in files if f.get("replaces")}
    for row in rows:
        if row["key"] in replacing:
            row["replaces"] = [
                {"collection": r["collection"], "target": r["target"], "tier": r["tier"]}
                for r in replacing[row["key"]]
            ]
    return replacing


def _assign_modes(files, swaps, assets, root, config, doomed_file_keys):
    """How each file gets into the library, and its size.

    Only a download that goes on seeding shares its files with the library through hard
    links. The sources of any other are deleted once the library has them, so it gets a
    file of its own: a clone where the file system has them, else a copy."""
    moving = set()
    if config.get("publish_mode", "auto") == "auto":
        moving = {str(Path(a["path"]).resolve()) for a in assets if a.get("moves")}
    # Estimate the bytes that would need a copy using the closest existing parent.
    # The actual link operation can still discover a mount boundary (EXDEV).
    ancestor = root
    while not ancestor.exists() and ancestor != ancestor.parent:
        ancestor = ancestor.parent
    target_device = ancestor.stat().st_dev
    for f in files:
        dest = Path(f["destination"])
        if "audio" in f:
            f["size"] = f["stamp"][2] + sum(a["stamp"][2] for a in f["audio"])
            continue
        if dest.exists() and _path_key(dest) not in doomed_file_keys:
            f["mode"] = "existing"
        elif (
            config.get("publish_mode") == "copy"
            or f["source"] in moving
            or Path(f["source"]).stat().st_dev != target_device
            and config.get("publish_mode") != "hardlink"
        ):
            f["mode"] = "copy"
        else:
            f["mode"] = "hardlink"
        f["size"] = f["stamp"][2]
    for swap in swaps:
        if swap["source"] in moving:
            swap["mode"] = "copy"


def _finalize_arc_mappings(arc_plans, rows):
    """Enrich per-arc pre-mapping entries with final matched video/subtitle counts and pauses."""
    if not arc_plans:
        return []
    by_key = {r["key"]: r for r in rows}
    entries = []
    for plan in arc_plans.values():
        for raw in plan.arcs:
            entry = {**raw, "paused_keys": list(raw.get("paused_keys") or ())}
            tkeys = entry["target_keys"]
            sub_conflicts = [
                k
                for k in tkeys
                if (by_key.get(k) or {}).get("status") == "subtitle_title_conflict"
            ]
            if sub_conflicts:
                for k in sub_conflicts:
                    if k not in entry["paused_keys"]:
                        entry["paused_keys"].append(k)
                if entry["status"] == "matched":
                    sample = "、".join(sub_conflicts[:4]) + (
                        f" 等 {len(sub_conflicts)} 集" if len(sub_conflicts) > 4 else ""
                    )
                    entry["status"] = "paused"
                    entry["reason"] = "subtitle_title_conflict"
                    entry["message"] = (
                        f"篇目「{entry['arc']}」中 {sample} 存在字幕标题冲突，仅暂停冲突集，请人工核对"
                    )
            entry["videos"] = sum(
                1
                for k in tkeys
                if (by_key.get(k) or {}).get("status") in ("ready", "published")
            )
            entry["subtitles"] = sum(
                1
                for k in tkeys
                if (by_key.get(k) or {}).get("status") in ("ready", "published")
                and (by_key.get(k) or {}).get("subtitle_satisfied")
            )
            entries.append(entry)
    return entries


def _assemble_plan(
    ctx, rows, issues, files, swaps, extras, cleanup, outside_extras, arc_mappings=None
):
    bytes_by_path = {
        f["destination"]: f["size"] for f in files if f["mode"] in {"copy", "mux"}
    }
    plan = {
        "collection_id": ctx.cid,
        "rows": rows,
        "issues": issues,
        "files": files,
        "swaps": swaps,
        "extras": extras,
        "required_bytes": sum(bytes_by_path.values()),
        "settings_stamp": settings_stamp(ctx.config, ctx.collection),
        "decision_stamp": token(media_choices(ctx.decisions)),
    }
    if cleanup:
        plan["extra_cleanup"] = [list(r) for r in cleanup]
    if outside_extras:
        plan["outside_extras"] = outside_extras
    if ctx.kept_extras:
        plan["kept_extras"] = ctx.kept_extras
    if arc_mappings:
        plan["arc_mappings"] = arc_mappings
    if ctx.held_subtitles:
        plan["held_subtitles"] = ctx.held_subtitles
    if any(r.get("sidecars") for r in rows):
        plan["sidecars_skipped"] = bool(ctx.decisions.get("skip_sidecars"))
    plan["progress"] = {
        "total": len(rows),
        "downloaded": sum(r["downloaded"] for r in rows),
        "subtitled": sum(r["subtitle_satisfied"] for r in rows),
        "published": sum(r["published"] for r in rows),
        "waived": sum(r["waived"] for r in rows),
    }
    plan["id"] = plan["plan_version"] = plan_version(plan)
    return plan


def build_plan(data_dir, config, collection, assets, decisions=None):
    with persistent_probe_cache(data_dir), plan_caches():
        return _build_plan_inner(data_dir, config, collection, assets, decisions)


def _build_plan_inner(data_dir, config, collection, assets, decisions=None):
    decisions = decisions or {}
    cid = str(collection["id"])
    if any(a.get("specials_as_episodes") for a in assets):
        collection = {**collection, "specials_as_episodes": True}
    targets = {t["key"]: t for t in collection["targets"]}
    root = library_root(config, collection)
    roots = source_roots(data_dir, config)
    naming = _plan_naming(data_dir, config, collection, root)
    listing = []
    arc_plans = {}
    assets, roles = sort_files(
        collection, assets, decisions, collection.get("film_neighbours")
    )
    found, issues, extras = source_entries(
        data_dir,
        config,
        collection,
        assets,
        decisions,
        targets,
        listing,
        roles,
        arc_plans=arc_plans,
    )
    on_disk = {(a.get("transfer_id"), a.get("relative")): a["path"] for a in assets}
    unready = {i.get("relative") for i in issues if i["code"] in {"FILE_UNAVAILABLE", "PATH_ESCAPE"}}
    describe_unmatched(
        collection,
        listing,
        lambda v: v["relative"] not in unready
        and _measured_length(Path(on_disk[v["transfer_id"], v["relative"]]), config),
    )
    extra_videos = extra_video_ids(extras)
    ignored, waiting = defaultdict(list), defaultdict(list)
    for v in listing:
        if v.get("extra") or v["keys"] and set(v["keys"]) <= set(targets):
            continue
        if v["mapping"] == "manual" and not v["keys"]:
            ignored[v["transfer_id"]].append(Path(v["relative"]))
        else:
            reason = (
                "outside" if v["keys"] or v["mapping"] == "film"
                else "unready" if v["relative"] in unready
                else "waiting"
            )
            waiting[v["transfer_id"]].append((Path(v["relative"]), reason))
    indexed, videos = indexed_subtitles(
        assets,
        found,
        roots,
        collection,
        extra_videos=extra_videos,
        arc_plans=arc_plans,
    )
    audio_index = indexed_audio(assets, found, roots, collection, extra_videos=extra_videos)
    found = movie_parts.fold(found)
    prior, retired = _publication_history(data_dir, cid)
    installed_versions = active_versions(data_dir, cid)
    transfer_meta = _unknown_tier_transfers(data_dir, installed_versions)
    # Items of this collection that a BD release (here or in another collection) replaced.
    swept = replaced_items(data_dir, cid)
    swept_episodes = {k: v for k, v in swept.items() if not k.startswith(EXTRA_PREFIX)}
    swept_extras = {v["source"] for k, v in swept.items() if k.startswith(EXTRA_PREFIX)}
    found = _without_retired_sources(found, installed_versions, retired)
    transfer_keys, installed_by_transfer = _episodes_by_transfer(
        found, installed_versions
    )
    sub_meta = collection.get("subscription") or {}
    allow_v2_replace = bool(config.get("rss_v2_enabled", False)) and bool(
        collection.get("allow_v2_replace", sub_meta.get("allow_v2_replace", False))
    )
    loaded = pool(data_dir, collection)
    decisions = sanitize_subtitles(decisions, loaded, fits_episode)
    loaded, bundles = bundled_subtitles(
        loaded, assets, collection, videos, arc_plans=arc_plans
    )
    all_arc_names = {}
    key_arc = {}
    for ap in arc_plans.values():
        all_arc_names.update(ap.all_arc_names)
        key_arc.update(ap.key_arc)
    ctx = _PlanContext(
        data_dir=data_dir,
        config=config,
        collection=collection,
        cid=cid,
        targets=targets,
        root=root,
        roots=roots,
        naming=naming,
        decisions=decisions,
        prior=prior,
        reported={
            r["key"]: r for r in (collection.get("report") or {}).get("rows") or ()
            if isinstance(r, dict) and r.get("key")
        },
        installed_versions=installed_versions,
        transfer_meta=transfer_meta,
        swept_episodes=swept_episodes,
        transfer_keys=transfer_keys,
        installed_by_transfer=installed_by_transfer,
        allow_v2_replace=allow_v2_replace,
        sub_meta=sub_meta,
        loaded=loaded,
        bundles=bundles,
        indexed=indexed,
        audio_index=audio_index,
        ordering_issue=_ordering_issue(data_dir, root, collection),
        transfer_roles=dict(collection.get("transfer_roles") or {}),
        arc_plans=arc_plans,
        all_arc_names=all_arc_names,
        key_arc=key_arc,
        ignored_extras=ignored,
        held_subtitles=held_subtitles(assets, indexed, bundles, waiting),
    )
    # 对尚未命中的多个源视频并行预探测，减少整季首次规划等待时间。
    preprobe(
        [
            opt["path"]
            for key in targets
            for opt in found.get(key, ())
            if opt.get("path")
            and not (
                (prev := ctx.reported.get(key))
                and prev.get("status") == "published"
                and prev.get("published")
                and not prev.get("issues")
                and prev.get("source") == str(opt["path"])
            )
        ],
        config,
        data_dir=data_dir,
    )
    rows, files, swaps = [], [], []
    for key, target in targets.items():
        rows.append(_plan_target(ctx, key, target, found.get(key, []), files, swaps))
    files = _drop_blocked_files(rows, files)
    replacing = _settle_replaces(files, rows)
    doomed_files = {p for group in replacing.values() for r in group for p in r["files"]}
    ctx.film_home = next((Path(f["destination"]).parent for f in files if f["key"] == "movie"), None)
    extra_doomed, extra_cleanup, outside_extras = retiring_extras(ctx, replacing)
    doomed_files |= extra_doomed
    doomed_file_keys = {_path_key(Path(p)) for p in doomed_files}
    for row in rows:
        issues.extend(row["issues"])
    if not ctx.ordering_issue and any(row["destination"] for row in rows):
        add_extras(
            ctx, assets, extras, files, issues, swept_extras, extra_doomed, extra_cleanup
        )
    _assign_modes(files, swaps, assets, root, config, doomed_file_keys)
    arc_mappings = _finalize_arc_mappings(arc_plans, rows)
    plan = _assemble_plan(
        ctx,
        rows,
        issues,
        files,
        swaps,
        extras,
        extra_cleanup,
        outside_extras,
        arc_mappings=arc_mappings,
    )
    plan["videos"] = listing
    _deduplicate_candidates(plan)
    return plan


def expand_candidate(entry: dict, shared_pool: dict | None) -> dict:
    """将行内候选引用与共享候选池合并为完整候选对象。"""
    ref = entry.get("ref")
    if not ref or not isinstance(shared_pool, dict):
        return entry
    base = shared_pool.get(ref)
    if not isinstance(base, dict):
        return entry
    merged = {**base, **{k: v for k, v in entry.items() if k != "ref"}}
    return merged


def _deduplicate_candidates(plan: dict) -> None:
    """H76：跨多集重复出现的未分集字幕候选只存入共享池一次，各集保留引用与单集差异。

    严格以 ``(id, sha256)`` 识别同一内容，绝不合并同名但内容不同的文件；保留每集原有排序、
    可选性与已选字幕（``row["subtitle"]``）的完整校验值。
    """
    rows = plan.get("rows") or []
    if len(rows) <= 1:
        return
    counts: dict[tuple[str, str], int] = defaultdict(int)
    id_hashes: dict[str, set[str]] = defaultdict(set)
    for row in rows:
        seen_in_row: set[tuple[str, str]] = set()
        for cand in row.get("candidates") or ():
            cid = cand.get("id")
            if not cid or cand.get("source") == "embedded":
                continue
            sha = str(cand.get("sha256") or "")
            key = (cid, sha)
            id_hashes[cid].add(sha)
            if key not in seen_in_row:
                seen_in_row.add(key)
                counts[key] += 1

    # 仅去重出现在多于 1 集且同一 id 对应唯一内容摘要的候选。
    shared_keys = {
        key for key, n in counts.items() if n > 1 and len(id_hashes[key[0]]) == 1
    }
    if not shared_keys:
        return

    # 每集不同的字段（如片长校验结果、同集副本、需手动归属状态）留在行内引用，其余存入共享池。
    per_row_fields = {
        "needs_assignment",
        "trusted",
        "invalid",
        "warning",
        "skipped",
        "same_as",
        "copies",
        "title_conflict",
        "overrun",
    }
    pool: dict[str, dict] = {}
    for row in rows:
        new_cands = []
        for cand in row.get("candidates") or ():
            cid = cand.get("id")
            sha = str(cand.get("sha256") or "")
            if (cid, sha) not in shared_keys:
                new_cands.append(cand)
                continue
            base = pool.get(cid)
            if base is None:
                base = {
                    k: v for k, v in cand.items() if k not in per_row_fields and k != "preview"
                }
                if cand.get("preview"):
                    base["has_preview"] = True
                pool[cid] = base
            ref_entry = {"id": cid, "ref": cid}
            for k, v in cand.items():
                if k in ("id", "preview"):
                    continue
                if k not in base or base[k] != v:
                    ref_entry[k] = v
            new_cands.append(ref_entry)
        row["candidates"] = new_cands
    if pool:
        plan["subtitle_candidates"] = pool
