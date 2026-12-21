import type { CollectionBase, CollectionSummary } from "../api/types";
import { byFavorite, isFavorited } from "./favorites";
import { sourceTierOf } from "./status";

export type WatchFilter = "all" | "unwatched" | "watching" | "watched";
export const watchFilters: [WatchFilter, string][] = [
  ["all", "全部"],
  ["unwatched", "没看过"],
  ["watching", "在看"],
  ["watched", "已看完"],
];

export type SourceFilter = "all" | "bd" | "web" | "unknown";
export const sourceFilters: [SourceFilter, string][] = [
  ["all", "全部片源"],
  ["bd", "BD 压制"],
  ["web", "WEB 源"],
  ["unknown", "片源未知"],
];

export function matchesWatchFilter(c: CollectionBase, key: WatchFilter): boolean {
  return key === "all" || c.readiness?.watch?.state === key;
}

export function matchesSourceFilter(c: CollectionBase, key: SourceFilter): boolean {
  if (key === "all") return true;
  const tier = sourceTierOf(c);
  if (key === "bd") return tier === "bd" || tier === "mixed";
  if (key === "web") return tier === "web" || tier === "mixed";
  return tier === "unknown" || tier === null;
}

// 番剧、剧场版、特别篇分开看。元数据库只分「剧集」和「电影」，没有 OVA 这一类：
// OVA 在那边大多记在剧集的特别篇（S00）里，所以只收特别篇的片单归到「特别篇 · OVA」。
export type KindFilter = "all" | "series" | "movie" | "special";
export const kindFilters: [KindFilter, string][] = [
  ["all", "全部"],
  ["series", "番剧"],
  ["movie", "剧场版"],
  ["special", "特别篇 · OVA"],
];
export const KIND_KEY = "hoshi:library-kind";

export function kindOf(c: CollectionBase): Exclude<KindFilter, "all"> {
  if (c.work.kind === "movie") return "movie";
  const seasons = (c.targets || []).map((t) => t.season);
  return seasons.length && seasons.every((season) => season === 0) ? "special" : "series";
}

export function matchesKindFilter(c: CollectionBase, key: KindFilter): boolean {
  return key === "all" || kindOf(c) === key;
}

/** 每一排的计数只受其余条件约束。先筛片单、按收藏时间排序，再由海报墙按作品归组。 */
export function filterLibrary(
  all: CollectionSummary[],
  needle: string,
  kindFilter: KindFilter,
  watchFilter: WatchFilter,
  sourceFilter: SourceFilter,
  favoriteOnly: boolean,
) {
  const kindCountBase: CollectionSummary[] = [];
  const watchCountBase: CollectionSummary[] = [];
  const sourceCountBase: CollectionSummary[] = [];
  const favorites: CollectionSummary[] = [];
  const items: CollectionSummary[] = [];
  for (const c of all) {
    if (needle) {
      const titles = [c.work.title, c.work.original_title, ...(c.work.aliases || [])];
      if (!titles.join("\n").toLowerCase().includes(needle)) continue;
    }
    const favorite = isFavorited(c);
    if (favoriteOnly && !favorite) continue;
    const kind = matchesKindFilter(c, kindFilter);
    const watch = matchesWatchFilter(c, watchFilter);
    const source = matchesSourceFilter(c, sourceFilter);
    if (watch && source) kindCountBase.push(c);
    if (kind && source) watchCountBase.push(c);
    if (kind && watch) sourceCountBase.push(c);
    if (kind && watch && source) {
      items.push(c);
      if (favorite) favorites.push(c);
    }
  }
  if (favoriteOnly) items.sort(byFavorite);
  return { kindCountBase, watchCountBase, sourceCountBase, favorites, items };
}

export function savedKind(): KindFilter {
  try {
    const kind = localStorage.getItem(KIND_KEY);
    return kindFilters.some(([key]) => key === kind) ? (kind as KindFilter) : "all";
  } catch {
    return "all";
  }
}

// 片库默认是一面海报墙，像媒体库那样翻；要暂停、删除、看下载进度时切到列表。选过的看法记在浏览器里。
export type LibraryView = "posters" | "list";
export const VIEW_KEY = "hoshi:library-view";
export function savedView(): LibraryView {
  try {
    return localStorage.getItem(VIEW_KEY) === "list" ? "list" : "posters";
  } catch {
    return "posters";
  }
}
