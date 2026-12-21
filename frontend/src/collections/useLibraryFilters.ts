import { useMemo, useState } from "react";
import type { CollectionBase, CollectionList } from "../api/types";
import {
  filterLibrary,
  KIND_KEY,
  type KindFilter,
  kindOf,
  type LibraryView,
  savedKind,
  savedView,
  type SourceFilter,
  VIEW_KEY,
  type WatchFilter,
} from "./filters";
import { countWorks } from "./groups";

/** 片库顶上的筛选和看法：选了什么、筛出来哪些片单（items）、每排按钮上的数字从哪几张里数。 */
export function useLibraryFilters(
  all: CollectionList["items"],
  search: string,
  replaceSearch: (search: string) => void,
) {
  const favoriteOnly = new URLSearchParams(search).get("favorite") === "1";
  function setFavoriteOnly(enabled: boolean) {
    const params = new URLSearchParams(search);
    if (enabled) params.set("favorite", "1");
    else params.delete("favorite");
    replaceSearch(params.toString());
  }
  const [watchFilter, setWatchFilter] = useState<WatchFilter>("all");
  const [sourceFilter, setSourceFilter] = useState<SourceFilter>("all");
  const [pickedKind, setPickedKind] = useState<KindFilter>(savedKind);
  const [name, setName] = useState("");
  const [view, setView] = useState<LibraryView>(savedView);
  function show(next: LibraryView) {
    setView(next);
    try {
      localStorage.setItem(VIEW_KEY, next);
    } catch {
      // 存不下也不要紧，只是下次打开回到海报墙。
    }
  }
  // 选过的类型和看法一样记在浏览器里：只想看番剧的人，下次打开还是只有番剧。
  function showKind(next: KindFilter) {
    setPickedKind(next);
    try {
      localStorage.setItem(KIND_KEY, next);
    } catch {
      // 存不下也不要紧，只是下次打开回到全部。
    }
  }
  // 片库里有哪几类。只有一类时不画这排按钮；记下的那一类已经没有片单时当作「全部」。
  const kinds = useMemo(() => new Set(all.map(kindOf)), [all]);
  const kindFilter: KindFilter =
    pickedKind !== "all" && kinds.has(pickedKind) ? pickedKind : "all";
  // 观看状态只有连上 Plex 才有。
  const watchKnown = all.some((c) => c.readiness?.watch);
  const needle = name.trim().toLowerCase();
  // useMemo：筛选条件和片单都没变时沿用同一批数组，下面按作品归组才不用每次重画都重来。
  const results = useMemo(
    () => filterLibrary(all, needle, kindFilter, watchFilter, sourceFilter, favoriteOnly),
    [all, needle, kindFilter, watchFilter, sourceFilter, favoriteOnly],
  );
  // 海报墙一部作品一张海报，列表一张片单一行：筛选按钮上的数字跟着当前的看法数。
  const tally = (list: CollectionBase[]) => (view === "posters" ? countWorks(list) : list.length);
  const hasOtherFilters =
    kindFilter !== "all" || watchFilter !== "all" || sourceFilter !== "all" || needle !== "";
  function resetFilters() {
    showKind("all");
    setWatchFilter("all");
    setSourceFilter("all");
    setName("");
    setFavoriteOnly(false);
  }
  return {
    view,
    show,
    kinds,
    kindFilter,
    showKind,
    watchKnown,
    watchFilter,
    setWatchFilter,
    sourceFilter,
    setSourceFilter,
    name,
    setName,
    ...results,
    tally,
    favoriteOnly,
    setFavoriteOnly,
    hasFilters: favoriteOnly || hasOtherFilters,
    onlyFavoriteFilter: favoriteOnly && !hasOtherFilters,
    resetFilters,
  };
}

export type LibraryFilterState = ReturnType<typeof useLibraryFilters>;
