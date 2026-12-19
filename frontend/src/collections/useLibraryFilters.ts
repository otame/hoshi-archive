import { useMemo, useState } from "react";
import type { CollectionBase, CollectionList } from "../api/types";
import {
  KIND_KEY,
  type KindFilter,
  kindOf,
  type LibraryView,
  matchesKindFilter,
  matchesSourceFilter,
  matchesWatchFilter,
  savedKind,
  savedView,
  type SourceFilter,
  VIEW_KEY,
  type WatchFilter,
} from "./filters";
import { countWorks } from "./groups";

/** 片库顶上的筛选和看法：选了什么、筛出来哪些片单（items）、每排按钮上的数字从哪几张里数。 */
export function useLibraryFilters(all: CollectionList["items"]) {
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
  const { kindCountBase, watchCountBase, sourceCountBase, items } = useMemo(() => {
    const searchMatched = all.filter(
      (c) =>
        !needle ||
        [c.work.title, c.work.original_title, ...(c.work.aliases || [])]
          .join("\n")
          .toLowerCase()
          .includes(needle),
    );
    // 每排按钮上的数字，是其余几排筛完之后、这一排各选项各有多少。
    const watched = searchMatched.filter((c) => matchesWatchFilter(c, watchFilter));
    const sourced = searchMatched.filter((c) => matchesSourceFilter(c, sourceFilter));
    const sourceCountBase = watched.filter((c) => matchesKindFilter(c, kindFilter));
    return {
      kindCountBase: watched.filter((c) => matchesSourceFilter(c, sourceFilter)),
      watchCountBase: sourced.filter((c) => matchesKindFilter(c, kindFilter)),
      sourceCountBase,
      items: sourceCountBase.filter((c) => matchesSourceFilter(c, sourceFilter)),
    };
  }, [all, needle, kindFilter, watchFilter, sourceFilter]);
  // 海报墙一部作品一张海报，列表一张片单一行：筛选按钮上的数字跟着当前的看法数。
  const tally = (list: CollectionBase[]) => (view === "posters" ? countWorks(list) : list.length);
  const hasFilters =
    kindFilter !== "all" || watchFilter !== "all" || sourceFilter !== "all" || needle !== "";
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
    kindCountBase,
    watchCountBase,
    sourceCountBase,
    items,
    tally,
    hasFilters,
  };
}

export type LibraryFilterState = ReturnType<typeof useLibraryFilters>;
