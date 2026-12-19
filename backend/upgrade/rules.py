"""自动洗版的判断：这张片单要不要洗，搜到的发行包里挑哪一个。

全是纯函数，不碰网络和文件。自动下载没有人把关，所以宁可漏掉也不能下错：

- 发行包标题里必须有一段「就是这部作品的名字」，名字后面只能跟季号、集数范围和技术标记。
  「作品名 2」「作品名 外传」这类多出一截名字的一律不要。
- 第二季及以后必须在标题里写明季号；没写季号的只当作第一季。
- 片单不是从这一季第 1 集开始的（元数据站把续作并进同一季，记成 S01E29–E38），
  标题必须写明集号：「[S1 Fin]」在发行组那里说的是前半段，重新发布也还是那些集。
  发行组把这一段叫作第二季时（见 ``release_seasons.parts``），写「S2」「第二季」的包
  正好就是这一段，可以用。
- 片单的集分两段播出（中间隔了几个月，见 ``release_seasons.parts``）时，标题必须写明
  集号：只写「S01」「[Fin]」的包常常只有前一段。
- 标题里的年份和作品播出年份对不上的不要；有同名作品（重制版）时，标题必须写年份。
- 电影的别名里常有不带副标题的系列名（「ACCA13区監察課」之于「ACCA13区監察課 Regards」），
  只写系列名的是 TV 版的包，不算这部电影的名字。
- 标题写的集数比这一季多的不要；只有 OVA / SP 的包不要。
- 发布时片单里最后一集还没播出的不要：它不可能含有片单要的全部集。标题没写集数时，
  这是认出「分两段播出的季只出了前一段」「同名系列的 TV 版」的线索。
- 只要 BDRip / BD Remux，不要原盘、WEB 和认不出类型的。
"""

import re
import unicodedata
from datetime import datetime

from ..bd_structure import fold_title, seasons_in, titles_of
from ..media.ledger import classify_release_source
from ..release_groups import canonical_name, preferred_name
from ..release_titles import names_work, published_before_airing, title_years, year_conflicts
from ..transfers import season_pack

_GROUP_SPLIT = re.compile(r"[,，、;；\n\r]+")
# 判断电影标题是不是其实在说一部剧集：借用整季包的集数识别。
_ANY_SERIES = {
    "policy": {"season_pack": True},
    "targets": [{"season": 1, "episode": 1}, {"season": 1, "episode": 2}],
}
_LOW_RESOLUTIONS = frozenset({"720p", "480p"})
BD_TYPES = frozenset({"bdrip", "remux"})
# title_evidence 给出的这两种原因说明标题一个集号都没写（「[Fin]」「[S1 Complete]」）。
_NO_EPISODES = frozenset({"vague", "complete"})


def parse_groups(text):
    """「指定压制组」设置里的组名，按填写顺序，越靠前越优先。"""
    names, seen = [], set()
    for part in _GROUP_SPLIT.split(str(text or "")):
        name = canonical_name(part)
        key = preferred_name(part)
        if name and key not in seen:
            seen.add(key)
            names.append(name)
    return names


def group_keys(names):
    return [preferred_name(name) for name in names]


def enabled(config):
    return config.get("upgrade_web", "off") != "off" or bool(config.get("upgrade_bd"))


def wanted(config, tiers, groups):
    """这张片单现在该不该洗版。

    ``tiers``：已入库各集的片源（``bd`` / ``web`` / ``unknown``）。
    ``groups``：已入库各集的压制组（``preferred_name`` 归一后的集合）。
    返回 ``(want, reason)``；不需要洗时 ``want`` 是 ``None``，``reason`` 说明原因。
    ``want["accept"]`` 是只接受的组名列表，``None`` 表示任意组。
    """
    listed = parse_groups(config.get("upgrade_groups"))
    keys = group_keys(listed)
    if not tiers:
        return None, "还没有入库的集"

    def rank(key):
        """这一集的压制组在名单里排第几；不在名单里算最后。"""
        ranks = [keys.index(g) for g in groups.get(key, ()) if g in keys]
        return min(ranks) if ranks else len(keys)

    kinds = set(tiers.values())
    if "web" in kinds:
        mode = config.get("upgrade_web", "off")
        if mode == "off":
            return None, "「WEB 换成 BD」没有开启"
        if mode == "groups" and not listed:
            return None, "还没有填写指定压制组"
        accept = listed if mode == "groups" else None
        # 已经有几集是名单里的 BD：新的整季包会把它们一起换掉，不能换成更靠后的组。
        best = min((rank(k) for k, tier in tiers.items() if tier == "bd"), default=len(keys))
        if best < len(keys):
            accept = listed[: best + 1]
        return {"rule": "web", "accept": accept, "prefer": listed}, ""
    if kinds == {"bd"}:
        if not config.get("upgrade_bd") or not listed:
            return None, "「BD 换成指定压制组」没有开启"
        worst = max(rank(key) for key in tiers)
        if worst == 0:
            return None, f"已经是首选压制组 {listed[0]}"
        return {"rule": "group", "accept": listed[:worst], "prefer": listed[:worst]}, ""
    return None, "认不出已入库文件是 WEB 还是 BD"


def target_season(collection):
    """片单对应的季号；电影返回 ``None``。跨季或特别篇片单抛 ``ValueError``。"""
    if (collection.get("work") or {}).get("kind") == "movie":
        return None
    seasons = {
        t.get("season")
        for t in collection.get("targets") or []
        if isinstance(t.get("season"), int)
    }
    if len(seasons) != 1 or min(seasons) < 1:
        raise ValueError("只支持单独一季的片单")
    return next(iter(seasons))


def _first_episode(collection):
    return min(
        (
            t["episode"]
            for t in collection.get("targets") or []
            if isinstance(t.get("episode"), int)
        ),
        default=1,
    )


def namesake(work, other):
    """``other`` 是不是和 ``work`` 同名的另一部作品（重制版、同名旧作）。"""
    if str(other.get("source_id")) == str(work.get("source_id")):
        return False
    mine = {key for key in map(fold_title, titles_of(work)) if len(key) >= 2}
    return bool(mine.intersection(map(fold_title, titles_of(other))))


def _runs_past_season(title, season, size):
    """标题写的集数比这一季实际的集数多。不知道这一季有几集时，按片单里的集算。"""
    if not size:
        return True
    whole = {
        "policy": {"season_pack": True},
        "targets": [{"season": season, "episode": i} for i in range(1, size + 1)],
    }
    return season_pack.title_evidence(title, whole)[1] == "wider"


def _season_problem(title, name, collection, season, season_size):
    """整季包的标题能不能覆盖片单里这一季的集；能的时候返回 ``None``。"""
    disposition, cause = season_pack.title_evidence(title, collection)
    if disposition == "incompatible":
        return "没有覆盖整季"
    if cause == "part":
        # 片单是元数据站并进这一季的后一段（S01E29–E38），标题按发行组的叫法写了
        # 「S2」「第二季」「Part 2」或这一段的集号。这一段必须正好是片单要的全部集：
        # 只换掉其中一段的包，其余的集还得另找，交给人去下。
        part = season_pack.title_part(title, collection)
        wanted = {t["episode"] for t in collection.get("targets") or []}
        if not part or set(range(part["first"], part["last"] + 1)) != wanted:
            return "只覆盖片单里的其中一段"
        return None
    if cause == "wider" and _runs_past_season(title, season, season_size):
        return "标题里的集数比这一季多"
    if disposition == "review" and cause != "vague":
        return "标题里的季或集数需要人工核对"
    advertised = seasons_in(name)
    if advertised and advertised != {season}:
        return "不是单独这一季的发行包"
    if not advertised and season != 1:
        return "标题没有写明是第几季"
    if cause in _NO_EPISODES and _first_episode(collection) > 1:
        return "标题没写集数，分不清是不是这一段"
    if cause in _NO_EPISODES and _split_parts(collection, season) > 1:
        # 隔了几个月才播后一段：「S01」「[Fin]」常常是前一段出 BD 时的包，重新发布也一样。
        return "片单分两段播出，标题没写集数，分不清两段是不是都有"
    return None


def _split_parts(collection, season):
    """片单在这一季里跨了几段（``release_seasons.parts`` 切出的、隔了几个月播出的几段）。"""
    return sum(1 for part in collection.get("parts") or () if part.get("season") == season)


def reject_reason(
    item,
    collection,
    *,
    accept=None,
    config=None,
    skip=(),
    require_year=False,
    season_size=None,
):
    """这个搜索结果不能用来自动洗版的原因；可以用时返回 ``None``。

    ``require_year``：元数据里有同名的另一部作品，标题必须写明年份才能分清。
    ``season_size``：这一季实际有几集（片单可能只选了其中几集）。
    """
    config = config or {}
    title = item.get("title") or ""
    work = collection.get("work") or {}
    if item.get("id") in skip:
        return "已经试过"
    kind = item.get("type")
    # VCB-Studio 这类只出 BD 的组，标题里常常不写 BDRip。
    if kind not in BD_TYPES and not (
        kind == "unknown" and classify_release_source(title) == "bd"
    ):
        return "不是 BDRip 或 BD Remux"
    if item.get("seeders") == 0:
        return "没有做种"
    resolution = item.get("resolution")
    if resolution in _LOW_RESOLUTIONS and resolution != config.get("release_resolution"):
        return "分辨率低于 1080p"
    name = unicodedata.normalize("NFKC", title)
    try:
        season = target_season(collection)
    except ValueError as exc:
        return str(exc)
    if season is None:
        cause = season_pack.title_evidence(title, _ANY_SERIES)[1]
        if seasons_in(name) or cause in {"episodes", "wider", "ambiguous"}:
            return "标题像是剧集而不是电影"
    elif problem := _season_problem(title, name, collection, season, season_size):
        return problem
    if not names_work(title, work):
        return "标题和作品名对不上"
    if year_conflicts(title, collection):
        return "标题里的年份和播出年份对不上"
    if published_before_airing(item, collection):
        return "发布时片单里最后一集还没播出"
    if require_year and not title_years(title, collection):
        return "有同名作品，标题里没写年份"
    if accept is not None:
        allowed = set(group_keys(accept))
        if not allowed.intersection(preferred_name(g) for g in item.get("groups") or []):
            return "不是指定压制组"
    return None


def pick(
    items,
    collection,
    *,
    accept=None,
    prefer=(),
    config=None,
    skip=(),
    require_year=False,
    season_size=None,
):
    """可以自动下载的候选，最合适的排最前。"""
    config = config or {}
    order = group_keys(prefer or [])
    wanted_type = config.get("release_type", "bdrip")
    wanted_resolution = config.get("release_resolution", "")

    def rank(item):
        ranks = [
            order.index(key)
            for key in (preferred_name(g) for g in item.get("groups") or [])
            if key in order
        ]
        try:
            published = datetime.fromisoformat(item.get("published") or "").timestamp()
        except (ValueError, OSError, OverflowError):
            published = float("-inf")
        seeders = item.get("seeders")
        return (
            min(ranks) if ranks else len(order),
            item.get("type") != wanted_type,
            bool(wanted_resolution) and item.get("resolution") != wanted_resolution,
            item.get("pack_status") == "review",
            -(seeders if seeders is not None else -1),
            -published,
            str(item.get("id")),
        )

    found = [
        item
        for item in items
        if reject_reason(
            item,
            collection,
            accept=accept,
            config=config,
            skip=skip,
            require_year=require_year,
            season_size=season_size,
        )
        is None
    ]
    return sorted(found, key=rank)
