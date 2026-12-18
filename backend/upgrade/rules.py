"""自动洗版的判断：这张片单要不要洗，搜到的发行包里挑哪一个。

全是纯函数，不碰网络和文件。自动下载没有人把关，所以宁可漏掉也不能下错：

- 发行包标题里必须有一段「就是这部作品的名字」，名字后面只能跟季号、集数范围和技术标记。
  「作品名 2」「作品名 外传」这类多出一截名字的一律不要。
- 第二季及以后必须在标题里写明季号；没写季号的只当作第一季。
- 标题写明了别的季、或者只写了片单里的其中一段，一律不要。发行组把这一段叫作第二季时
  （见 ``release_seasons.parts``），写「S2」「第二季」的包正好就是这一段，可以用。
- 标题说不清的包——没写集数（VCB 常见的「[Fin]」）、写了好几季（「[S1-S2 Fin]」）、
  集数范围比这一季多、季和集数的写法要人看——不凭标题排除，改为「按文件核对」：
  片单不是从这一季第 1 集开始的（元数据站把续作并进同一季，记成 S01E29–E38）、或者
  这一季分两段播出时，「[S1 Fin]」常常只有前一段，标题证明不了什么；种子的文件清单
  能。扫描器拿到文件清单后用入库时同一套对集方法核对（``files_cover``），片单要的每
  一集都对得上才下，对不上就换下一个包。第二季以后标题没写季号的仍然不要：文件名多半
  也不写季号，分不出是不是第一季。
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
from datetime import UTC, date, datetime, timedelta

from ..bd_structure import (
    NUMERAL,
    SEASON_RANGE,
    mask_titles,
    seasons_in,
    titles_of,
    work_names,
)
from ..media.ledger import classify_release_source
from ..release_groups import canonical_name, preferred_name
from ..transfers import season_pack

_GROUP_SPLIT = re.compile(r"[,，、;；\n\r]+")
_BRACKETS = re.compile(r"\[([^\[\]]*)\]|【([^【】]*)】|\(([^()]*)\)|（([^（）]*)）")
_BILINGUAL = re.compile(r"\s*[/／|｜]\s*")
# 出现这些之后的内容都是技术参数，不再当作名字看。
_HARD_TECH = re.compile(
    r"(?<![a-z0-9])(?:\d{3,4}[pi]|\d{3,4}x\d{3,4}|4k|uhd|bd[- .]?(?:rip|remux|box)|blu[- .]?ray|"
    r"remux|hevc|avc|av1|[xh][. ]?26[45]|flac|aac|ac3|dts|opus|(?:8|10|12)[- ]?bit|hi10p|"
    r"ma10p|ma444)(?![a-z0-9])",
    re.IGNORECASE,
)
# 名字后面允许出现、但不算名字的内容。单独的数字不在其中：「作品名 2」是续作。
_NEUTRAL = re.compile(
    rf"(?<![a-z0-9])s(?:eason[ ._-]*)?\d{{1,2}}(?![a-z0-9])"
    rf"|\b\d{{1,2}}(?:st|nd|rd|th)\s+season\b"
    rf"|第\s*{NUMERAL}\s*(?:季|期|シリーズ)"
    rf"|\d{{1,3}}\s*[-–~～]\s*\d{{1,3}}"
    rf"|全\s*{NUMERAL}\s*[話话集回]|\b\d{{1,3}}\s+episodes\b"
    rf"|(?<!\d)(?:19|20)\d{{2}}(?!\d)"
    rf"|(?<![a-z0-9])(?:tv|bd|dvd|fin|end|batch|the\s+complete\s+series|"
    rf"complete(?:\s+series)?|series)(?![a-z0-9])"
    # 特典只能跟在正片后面（「TV + SP」）；单独写 OVA / SP 的是另一个包。
    rf"|[+&＋]\s*(?:sps?|ovas?|oads?|specials?)(?![a-z0-9])"
    rf"|全集|合集|完结|完結|[tT][vV]全集",
    re.IGNORECASE,
)
_MOVIE_LEAD = re.compile(
    r"^(?:劇場版|剧场版|gekijou?ban|eiga|(?:the\s+)?movie)[\s:：._-]*", re.IGNORECASE
)
_MOVIE_TAIL = re.compile(
    r"(?<![a-z0-9])(?:the\s+)?movie(?![a-z0-9])|劇場版|剧场版", re.IGNORECASE
)
_YEAR = re.compile(r"(?<![0-9a-z])(19[5-9]\d|20\d{2})(?![0-9a-z])", re.IGNORECASE)
# 判断电影标题是不是其实在说一部剧集：借用整季包的集数识别。
_ANY_SERIES = {
    "policy": {"season_pack": True},
    "targets": [{"season": 1, "episode": 1}, {"season": 1, "episode": 2}],
}
_RESOLUTION = re.compile(r"\d{3,4}x\d{3,4}", re.IGNORECASE)
_LOW_RESOLUTIONS = frozenset({"720p", "480p"})
BD_TYPES = frozenset({"bdrip", "remux"})
# title_evidence 给出的这两种原因说明标题一个集号都没写（「[Fin]」「[S1 Complete]」）。
_NO_EPISODES = frozenset({"vague", "complete"})
# 元数据站记的是首播地的日期，发布站记的多是 UTC：留两天误差。BD 总在播出几个月后才出，
# 不会因为这两天误差放过一个不该要的包。
_AIRING_SLACK = timedelta(days=2)
# 做种数少于 FEW_SEEDERS 的包常常下不动：2026 年 12 月几个只有 0–4 个做种的整季包在下载器
# 里停在 11–71 % 好几天，同一季别的组的包却有五六十个做种。同一档压制组里只要有做种数
# 不少于 WELL_SEEDED 的候选，做种太少的就排到这一档最后，见 ``pick``。
FEW_SEEDERS = 5
WELL_SEEDED = 15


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


def _words(name):
    return re.findall(r"[^\W_]+", unicodedata.normalize("NFKC", str(name)))


# 电影名后面跟着这些词时，前面那一截还是这部电影的叫法（「X The Movie」写成「X」）。
_MOVIE_WORDS = frozenset({"the", "movie", "gekijouban", "gekijoban", "eiga", "劇場版", "剧场版"})


def _movie_words(name):
    text = _MOVIE_LEAD.sub("", unicodedata.normalize("NFKC", name).strip())
    return [word.casefold() for word in _words(text)]


def _movie_names(work):
    """电影的名字，去掉别名里只是系列名的那些。

    别名正好是这部电影另一个名字开头的一截、后面还有副标题（「ACCA13区監察課」之于
    「ACCA13区監察課 Regards」）时，它是系列名，TV 版的整季包也这样写。片名本身
    （title / original_title / english_title）照常保留。
    """
    names = [n for n in work_names(work) if isinstance(n, str) and n]
    own = {work.get(key) for key in ("title", "original_title", "english_title")}
    spelled = [_movie_words(n) for n in names]

    def series(name, words):
        return (
            name not in own
            and bool(words)
            and any(
                len(other) > len(words)
                and other[: len(words)] == words
                and not set(other[len(words) :]) <= _MOVIE_WORDS
                for other in spelled
            )
        )

    return [n for n, words in zip(names, spelled) if not series(n, words)]


def _name_patterns(work):
    patterns = []
    work = work or {}
    names = _movie_names(work) if work.get("kind") == "movie" else work_names(work)
    for name in names:
        if not isinstance(name, str):
            continue
        words = _words(name)
        if len("".join(words)) < 2:
            continue
        # 拉丁字母的名字后面不能紧跟字母数字（Title ≠ Titles）；中日文名字后面常常
        # 不留空格直接写「第二季」，多出来的字交给 _neutral 判断。
        boundary = "" if ord(words[-1][-1]) >= 0x2E80 else r"(?![^\W_])"
        patterns.append(
            re.compile(
                r"[\W_]*" + r"[\W_]*".join(map(re.escape, words)) + boundary,
                re.IGNORECASE,
            )
        )
    return patterns


def _neutral(tail):
    """名字后面这一截是否只有季号、集数、年份这类不算名字的内容。"""
    hard = _HARD_TECH.search(tail)
    if hard:
        tail = tail[: hard.start()]
    tail = SEASON_RANGE.sub(" ", tail)
    tail = _NEUTRAL.sub(" ", tail)
    return not re.search(r"[^\W_]", tail)


def _segments(title):
    """标题里可能写着作品名的各段：括号外的文字，以及括号里的内容。"""
    text = unicodedata.normalize("NFKC", str(title or "")).replace("_", " ")
    inside = [next(p for p in m.groups() if p is not None) for m in _BRACKETS.finditer(text)]
    outside = _BRACKETS.sub("\n", text).split("\n")
    for chunk in [*outside, *inside]:
        # 整段也算一个候选：「Fate/stay night」里的斜杠不是双语分隔。
        for part in dict.fromkeys([chunk, *_BILINGUAL.split(chunk)]):
            part = part.strip(" \t-–._")
            if part:
                yield part


def names_work(title, work):
    """标题里是否有一段正好是这部作品的名字（后面只跟季号、集数或技术标记）。"""
    patterns = _name_patterns(work)
    if not patterns:
        return False
    movie = (work or {}).get("kind") == "movie"
    for part in _segments(title):
        variants = [part]
        if movie and (lead := _MOVIE_LEAD.match(part)):
            variants.append(part[lead.end() :])
        for text in variants:
            for pattern in patterns:
                match = pattern.match(text)
                if not match:
                    continue
                tail = text[match.end() :]
                if movie:
                    tail = _MOVIE_TAIL.sub(" ", tail)
                if _neutral(tail):
                    return True
    return False


def _air_years(collection):
    years = set()
    work_year = (collection.get("work") or {}).get("year")
    for target in collection.get("targets") or []:
        raw = str(target.get("date") or target.get("air_date") or "")[:4]
        if raw.isdecimal():
            years.add(int(raw))
    if not years and isinstance(work_year, int):
        years.add(work_year)
    elif not years and str(work_year or "").isdecimal():
        years.add(int(work_year))
    return years


def _title_years(title, collection):
    text = _RESOLUTION.sub(" ", unicodedata.normalize("NFKC", str(title or "")))
    # 作品名里自带的数字（如「机甲 2087」）不是年份。
    text = mask_titles(text, titles_of(collection.get("work") or {}))
    return {int(y) for y in _YEAR.findall(text)}


def year_conflicts(title, collection):
    """标题里写了年份，但和这一季的播出年份对不上（多半是同名的另一部）。"""
    aired = _air_years(collection)
    found = _title_years(title, collection)
    if not aired or not found:
        return False
    low, high = min(aired) - 1, max(aired) + 3
    return not any(low <= year <= high for year in found)


def _first_episode(collection):
    return min(
        (
            t["episode"]
            for t in collection.get("targets") or []
            if isinstance(t.get("episode"), int)
        ),
        default=1,
    )


def _day(value):
    try:
        return date.fromisoformat(str(value or "")[:10])
    except ValueError:
        return None


def _last_aired(collection):
    """片单里最晚播出的一集是哪天；集都没有日期时退到作品的首播日。"""
    days = [
        _day(t.get("date") or t.get("air_date")) for t in collection.get("targets") or []
    ]
    days = [d for d in days if d]
    return max(days) if days else _day((collection.get("work") or {}).get("date"))


def published_before_airing(item, collection):
    """发行包发布时，片单里最后一集还没播出。不知道发布时间或播出日期时不判断。"""
    try:
        published = datetime.fromisoformat(str(item.get("published") or ""))
    except ValueError:
        return False
    if published.tzinfo:
        published = published.astimezone(UTC)
    aired = _last_aired(collection)
    return aired is not None and published.date() < aired - _AIRING_SLACK


def _name_key(name):
    return "".join(_words(name)).casefold()


def namesake(work, other):
    """``other`` 是不是和 ``work`` 同名的另一部作品（重制版、同名旧作）。"""
    if str(other.get("source_id")) == str(work.get("source_id")):
        return False
    mine = {key for key in map(_name_key, titles_of(work)) if len(key) >= 2}
    return bool(mine.intersection(map(_name_key, titles_of(other))))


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
    """整季包的标题能不能覆盖片单里这一季的集。

    能的时候返回 ``None``；不能时返回 ``(原因, 能不能按文件核对)``。标题说不清的
    （第二项为真）文件清单还能说清；标题写明了不对的（第二项为假）不用再看文件。
    """
    disposition, cause = season_pack.title_evidence(title, collection)
    if disposition == "incompatible":
        return "没有覆盖整季", False
    if cause == "part":
        # 片单是元数据站并进这一季的后一段（S01E29–E38），标题按发行组的叫法写了
        # 「S2」「第二季」「Part 2」或这一段的集号。这一段必须正好是片单要的全部集：
        # 只换掉其中一段的包，其余的集还得另找，交给人去下。
        part = season_pack.title_part(title, collection)
        wanted = {t["episode"] for t in collection.get("targets") or []}
        if not part or set(range(part["first"], part["last"] + 1)) != wanted:
            return "只覆盖片单里的其中一段", False
        return None
    if cause == "wider" and _runs_past_season(title, season, season_size):
        return "标题里的集数比这一季多", True
    if disposition == "review" and cause != "vague":
        return "标题里的季或集数需要人工核对", True
    advertised = seasons_in(name)
    if advertised and advertised != {season}:
        # 走到这里时写的季里一定有这一季（只写别的季的已经是 incompatible）：多季合集。
        return "不是单独这一季的发行包", True
    if not advertised and season != 1:
        return "标题没有写明是第几季", False
    if cause in _NO_EPISODES and _first_episode(collection) > 1:
        return "标题没写集数，分不清是不是这一段", True
    if cause in _NO_EPISODES and _split_parts(collection, season) > 1:
        # 隔了几个月才播后一段：「S01」「[Fin]」常常是前一段出 BD 时的包，重新发布也一样。
        return "片单分两段播出，标题没写集数，分不清两段是不是都有", True
    return None


def file_check(item, collection, season_size=None):
    """标题说不清、要拿种子的文件清单来核对的原因；标题本身就够了时返回 ``None``。"""
    try:
        season = target_season(collection)
    except ValueError:
        return None
    if season is None:
        return None
    title = item.get("title") or ""
    name = unicodedata.normalize("NFKC", title)
    found = _season_problem(title, name, collection, season, season_size)
    return found[0] if found and found[1] else None


def files_cover(paths, collection, release=""):
    """种子里的正片文件是不是对得上片单要的每一集。

    和入库时同一套对集方法（``season_pack.covered_episodes``）：VCB「[S1-S2 Fin]」的
    「S2」目录里 [13]–[24] 对上元数据站的 S01E13–E24。只盖住其中一段不算。
    """
    wanted = {
        t["episode"]
        for t in collection.get("targets") or []
        if isinstance(t.get("episode"), int)
    }
    return bool(wanted) and wanted <= season_pack.covered_episodes(
        paths, collection, release=release
    )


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
    files=False,
):
    """这个搜索结果不能用来自动洗版的原因；可以用时返回 ``None``。

    ``require_year``：元数据里有同名的另一部作品，标题必须写明年份才能分清。
    ``season_size``：这一季实际有几集（片单可能只选了其中几集）。
    ``files``：标题说不清的包（见 ``file_check``）先放过，下载前后再按文件清单核对。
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
    elif found := _season_problem(title, name, collection, season, season_size):
        problem, by_files = found
        if not (files and by_files):
            return problem
    if not names_work(title, work):
        return "标题和作品名对不上"
    if year_conflicts(title, collection):
        return "标题里的年份和播出年份对不上"
    if published_before_airing(item, collection):
        return "发布时片单里最后一集还没播出"
    if require_year and not _title_years(title, collection):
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
    files=False,
):
    """可以自动下载的候选，最合适的排最前。

    ``files`` 为真时，标题说不清的包也在候选里，带着 ``verify_files``（为什么要按文件
    核对）；同一档里排在标题就能核对整季的包后面。

    先按指定压制组的名次分档。同一档里，做种太少（少于 ``FEW_SEEDERS``）而这一档又有
    做种充足（不少于 ``WELL_SEEDED``）的候选时，做种少的排到这一档最后；然后才比片源
    类型、分辨率、标题能不能核对整季（``pack_status``）和做种数。

    选的是「下沉」而不是按做种数整体排序：标题写清「S01 | 01-13」的包能核对整季，
    比要人工核对的包更稳妥，做种数差不多时理应在前；只有差距大到一边几乎下不动时，
    能下完才更要紧。也不是直接剔除：做种好的那几个都提交不了时，做种少的还能试。
    压制组名次仍然排第一：指定组的包做种再少也先试，真的下不动时由扫描器按「卡住换下一个」
    处理（见 ``scanner``）。
    """
    config = config or {}
    order = group_keys(prefer or [])
    wanted_type = config.get("release_type", "bdrip")
    wanted_resolution = config.get("release_resolution", "")

    def group_rank(item):
        ranks = [
            order.index(key)
            for key in (preferred_name(g) for g in item.get("groups") or [])
            if key in order
        ]
        return min(ranks) if ranks else len(order)

    def rank(item):
        try:
            published = datetime.fromisoformat(item.get("published") or "").timestamp()
        except (ValueError, OSError, OverflowError):
            published = float("-inf")
        seeders = item.get("seeders")
        tier = group_rank(item)
        return (
            tier,
            tier in healthy and seeders is not None and seeders < FEW_SEEDERS,
            item.get("type") != wanted_type,
            bool(wanted_resolution) and item.get("resolution") != wanted_resolution,
            item.get("pack_status") == "review" or bool(item.get("verify_files")),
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
            files=files,
        )
        is None
    ]
    if files:
        found = [
            {**item, "verify_files": doubt}
            if (doubt := file_check(item, collection, season_size))
            else item
            for item in found
        ]
    # 哪几档压制组里有做种充足的候选。
    healthy = {
        group_rank(item)
        for item in found
        if (item.get("seeders") or 0) >= WELL_SEEDED
    }
    return sorted(found, key=rank)
