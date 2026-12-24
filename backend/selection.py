from fastapi import HTTPException

from . import catalog
from .catalog import matching, metadata
from .catalog.common import CatalogError


def resolve(library, body, *, archive=False):
    """Resolve the same snapshot of selected episodes for previews and collections."""
    ref = body.get("work_ref") or body.get("work") or {}
    if not isinstance(ref, dict):
        raise HTTPException(422, "无效的作品标识")
    provider, kind, sid = (
        ref.get("provider"),
        ref.get("kind"),
        str(ref.get("source_id", "")),
    )
    order = body.get("order", "aired")
    if (
        provider not in ("tmdb", "tvdb")
        or kind not in ("tv", "movie")
        or not sid.isdecimal()
        or not metadata.order_supported(provider, kind, order)
    ):
        raise HTTPException(422, "无效的作品来源、标识或集序")
    config = {**library.config(), "data_dir": library.folder}
    work = catalog.get_work(config, provider, kind, sid)
    available = catalog.get_episodes(config, provider, kind, sid, order)
    selected = body.get("keys", body.get("targets", []))
    if (
        not isinstance(selected, list)
        or not selected
        or not all(isinstance(k, str) for k in selected)
    ):
        raise HTTPException(422, "请先选择目标集")
    keys = set(selected)
    targets = [t for t in available if t["key"] in keys]
    if {t["key"] for t in targets} != keys:
        raise HTTPException(422, "所选集序不包含全部目标")
    link_source = body.get("subject_id")
    subject = str(link_source or "")
    has_subject = subject.isdecimal() and len(subject) < 15
    if kind == "tv":
        seasons = {t["season"] for t in targets}
        season_keys = {t["key"] for t in available if t["season"] in seasons}
        mapped: list[str] = []
        if has_subject:
            try:
                mapped = matching.season_mapping(
                    library.folder, config, int(subject), provider, kind, sid, order
                )
            except CatalogError:
                mapped = []
        if archive and len(seasons) > 1 and keys == season_keys:
            # One Bangumi card may describe just a cour of the combined archive.
            if set(mapped) != keys:
                link_source = None
        elif seasons == {0}:
            # 特别篇各自独立，可以只选其中几集。
            if mapped and set(mapped) != keys:
                link_source = None
        elif len(seasons) != 1 or keys != season_keys:
            if not mapped or set(mapped) != keys:
                raise HTTPException(
                    422, "请选择完整的一季，或海报条目已核实的完整播出季"
                )
        elif mapped and set(mapped) != keys:
            # Creating a full-season (or different-season) collection from a split-cour subject
            # must detach link_source so out-of-scope episodes never bleed into the original card.
            link_source = None
    if link_source and has_subject:
        group = metadata.group_of(order)
        decision_keys = [t.get("aired_key") or "" for t in targets] if group else sorted(keys)
        if matching.selection_conflicts(
            library.folder, config, int(subject), provider, kind, sid, "aired" if group else order, decision_keys
        ):
            link_source = None
    options = body.get("policy", {})
    if not isinstance(options, dict) or any(
        not isinstance(v, bool) for v in options.values()
    ):
        raise HTTPException(422, "下载偏好需要布尔值")
    policy = {
        "preview": False,
        "strict_simplified": False,
        "text_only": False,
        "allow_traditional": True,
        **options,
        "season_pack": kind == "tv",
    }
    return {
        "work": work,
        "order": order,
        "targets": targets,
        "policy": policy,
        "link_source": link_source,
    }
