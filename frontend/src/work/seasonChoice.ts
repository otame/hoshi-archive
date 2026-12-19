import type { Data } from "../api/client";

// 作品页选季的规则：这个集序下有哪些季，进来时默认选哪一季，选好的集对着哪个海报条目。

export function span(keys: string[]) {
  return keys.length > 3
    ? keys[0] + "–" + keys[keys.length - 1] + "（" + keys.length + " 集）"
    : keys.map((k) => (k === "movie" ? "电影正片" : k)).join("、");
}

const seasonHints: Record<string, string> = {
  single: "自动匹配 · 唯一正片季",
  date: "按首播日期匹配",
  title: "按标题季号匹配",
  latest: "默认选择最新已开播季",
  undated: "播出日期未知，可切换季",
};

// 换集序前选中的集（TMDB/TVDB 单集编号）。各集序的集号不同，单集编号相同，
// 换过去后按它在新集序里找对应的季。explicit：是用户自己选的，不是页面默认的。
export type Carry = { ids: string[]; explicit: boolean };

export const GROUP_ORDER = "group:";

// 剧集组给季起的名字只是「Season 2」「Specials」这类时，不再重复写在季号后面。
const plainSeasonName = /^(season\s*\d+|第\s*\d+\s*[季期]|specials?|特别篇|特別編)$/i;

const equal = (a: string[], b: string[]) =>
  a.length === b.length && a.every((k) => b.includes(k));

/** 这个集序下的季集：有哪几季、每季是哪些集、季怎么称呼。 */
export function seasonTable(data: Data | null, order: string) {
  const items: Data[] = data?.items || [];
  const seasons = [...new Set<number>(items.map((t) => t.season ?? 0))].sort(
    (a, b) => a - b,
  );
  const forSeason = (season: number) =>
    items.filter((t) => (t.season ?? 0) === season).map((t) => t.key as string);
  const groupOrder = order.startsWith(GROUP_ORDER);
  const seasonNames: Record<string, string> = data?.season_names || {};
  const seasonLabel = (s: number) => {
    const base = s ? "第 " + s + " 季" : "特别篇";
    const name = (seasonNames[String(s)] || "").trim();
    return name && !plainSeasonName.test(name) ? base + "（" + name + "）" : base;
  };
  return { items, seasons, forSeason, groupOrder, seasonLabel };
}

/**
 * 进来时默认选哪一季（defaultChoice）和写在旁边的理由（seasonHint）。
 * "mapped" 不是季号：海报条目核实过的播出范围对不上任何一整季时，选的是那一段集。
 */
export function defaultSeason({
  data,
  items,
  seasons,
  forSeason,
  groupOrder,
  order,
  carry,
  query,
  subject,
}: {
  data: Data | null;
  items: Data[];
  seasons: number[];
  forSeason: (season: number) => string[];
  groupOrder: boolean;
  order: string;
  carry: Carry | null;
  query: URLSearchParams;
  subject: string | null;
}) {
  // 换集序前选的集在这个集序里落在哪一季：整季对上的优先，否则取包含最多的那季。
  const carried = (() => {
    if (!carry?.ids.length) return undefined;
    const wanted = new Set(carry.ids);
    let best: number | undefined;
    let most = 0;
    for (const s of seasons) {
      const ids = items
        .filter((t) => (t.season ?? 0) === s)
        .map((t) => String(t.provider_episode_id));
      const shared = ids.filter((i) => wanted.has(i)).length;
      if (shared === wanted.size && shared === ids.length) return s;
      if (shared > most) [best, most] = [s, shared];
    }
    return best;
  })();
  // 网址里的集号按网址的集序数（没写就是播出集序，比如海报条目的本番对应范围）。剧集组集序下
  // 按每集记着的播出集号换成剧集组的集号；换不全就不用。
  const urlOrder = query.get("order") || "aired";
  const askedKeys = (query.get("keys") || "").split(",").filter(Boolean);
  const fromAired = new Map<string, string>(
    items.filter((t) => t.aired_key).map((t) => [t.aired_key as string, t.key as string]),
  );
  const translated =
    groupOrder && urlOrder === "aired" ? askedKeys.map((k) => fromAired.get(k)) : [];
  const sameOrder =
    order === urlOrder ||
    (askedKeys.length > 0 && translated.length === askedKeys.length && translated.every(Boolean));
  const incoming: string[] =
    order === urlOrder ? askedKeys : sameOrder ? (translated as string[]) : [];
  const verified: string[] = data?.mapped_season_keys || [];
  const mappedSeason = verified.length
    ? seasons.find((s) => equal(forSeason(s), verified))
    : undefined;
  const partial = verified.length > 0 && mappedSeason === undefined;
  const previous = sameOrder && incoming.length
    ? seasons.find((s) => equal(forSeason(s), incoming))
    : undefined;
  // 原集段已失效时不能静默扩大为整季。切换集序则按新集序重新匹配。
  const staleScope =
    subject && sameOrder && incoming.length > 0 &&
    previous === undefined && !equal(incoming, verified);
  const suggestion = data?.suggested_season;
  let defaultChoice = "";
  let seasonHint = "";
  // 换了集序：先跟着用户刚才自己选的集走，再按海报条目匹配；都没有时仍要选上一季。
  if (carry?.explicit && carried !== undefined) {
    defaultChoice = String(carried);
    seasonHint = "按切换前所选的集对应";
  } else if (previous !== undefined) {
    defaultChoice = String(previous);
    if (subject) seasonHint = "已匹配海报条目";
  } else if (subject && !staleScope && verified.length) {
    defaultChoice = partial ? "mapped" : String(mappedSeason);
    seasonHint = "已核实播出范围";
  } else if (subject && !staleScope && suggestion && seasons.includes(suggestion.season)) {
    defaultChoice = String(suggestion.season);
    seasonHint = seasonHints[suggestion.reason];
  } else if (carry && carried !== undefined) {
    defaultChoice = String(carried);
    seasonHint = "按切换前所选的集对应";
  } else if ((carry || (!subject && !query.has("keys"))) && seasons.length) {
    defaultChoice = String(seasons.find((s) => s > 0) ?? seasons[0]);
  }
  return { sameOrder, incoming, verified, partial, staleScope, defaultChoice, seasonHint };
}

/** 所选的集播到哪了：集号从第几集起（订阅时要减掉的偏移），离最近一集首播过了几天。 */
export function airingOf(season: Data[]) {
  const regularSeasonEps = season.filter(
    (t) => t.season != null && t.season > 0 && t.episode != null,
  );
  const distinctSeasons = new Set(regularSeasonEps.map((t) => t.season));
  const minEp =
    distinctSeasons.size === 1 && regularSeasonEps.length > 0
      ? Math.min(...regularSeasonEps.map((t) => Number(t.episode)))
      : 1;
  const suggestedOffset = minEp > 1 ? minEp - 1 : 0;
  const lastAir = Math.max(...regularSeasonEps.map(t => Date.parse(t.date)).filter(Number.isFinite));
  const daysSinceAir = Math.floor((Date.now() - lastAir) / 86_400_000);
  return { suggestedOffset, daysSinceAir };
}

/**
 * 这一页对着哪个海报条目：带着条目进来的就是它；直接从作品进来的，看所选的集正好对上哪一个已关联的条目。
 * scopeMismatch：带着条目进来，所选的集却已经不是它对应的那一段。
 */
export function activeSubject({
  data,
  kind,
  subject,
  keys,
  verified,
  sameOrder,
  incoming,
  chosen,
  picked,
  defaultChoice,
}: {
  data: Data | null;
  kind: string;
  subject: string | null;
  keys: string[];
  verified: string[];
  sameOrder: boolean;
  incoming: string[];
  chosen: string | null;
  picked: string;
  defaultChoice: string;
}) {
  const expectedSubjectKeys = verified.length ? verified : sameOrder ? incoming : [];
  const scopeMismatch = Boolean(
    subject &&
      kind === "tv" &&
      (expectedSubjectKeys.length > 0
        ? keys.length > 0 && !equal(keys, expectedSubjectKeys)
        : chosen !== null && picked !== "" && picked !== (defaultChoice || "1")),
  );
  const subjectScopeLabel = [
    data?.subject_library?.subject_title || "",
    expectedSubjectKeys.length > 0 ? span(expectedSubjectKeys) : "",
  ]
    .filter(Boolean)
    .join(" · ");
  const linkedSubjects: Data[] = Array.isArray(data?.linked_subjects)
    ? data.linked_subjects
    : [];
  const matchingLinked = !subject
    ? linkedSubjects.filter((ls: Data) =>
        kind === "movie"
          ? true
          : keys.length > 0 &&
            Array.isArray(ls.keys) &&
            equal(ls.keys as string[], keys),
      )
    : [];
  const activeLinked = matchingLinked.length === 1 ? matchingLinked[0] : null;
  const activeSubjectId = subject || (activeLinked ? String(activeLinked.subject_id) : null);
  const activeLibraryState = subject
    ? data?.subject_library
    : activeLinked?.library_state;
  const activeScopeLabel = subject
    ? subjectScopeLabel || undefined
    : activeLinked
      ? [
          activeLinked.title || "",
          kind === "tv" && Array.isArray(activeLinked.keys)
            ? span(activeLinked.keys)
            : "",
        ]
          .filter(Boolean)
          .join(" · ") || undefined
      : undefined;
  return { scopeMismatch, activeSubjectId, activeLibraryState, activeScopeLabel };
}
