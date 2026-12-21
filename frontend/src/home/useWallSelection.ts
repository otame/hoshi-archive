import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { safeSessionGet, safeSessionRemove, safeSessionSet } from "../lib/session";
import { bangumiFilters, defaults, type Filters, type View } from "./wallOptions";

// #/wall?view=airing 是从追番页等入口直达“当季在播”的链接。
function initialView(): View {
  const asked = new URLSearchParams(location.hash.split("?")[1] || "").get("view");
  if (asked === "airing" || asked === "season") return asked;
  return safeSessionGet("wall-view") === "airing" ? "airing" : "season";
}

function readSession<T>(key: string, fallback: T): T {
  try {
    return JSON.parse(safeSessionGet(key) || "null") ?? fallback;
  } catch {
    return fallback;
  }
}

function initialFilters(): Filters {
  const current = readSession<Partial<Filters> | null>("wall-v3-filter", null);
  if (current) return { ...defaults, ...current };
  const previous = readSession<Partial<Filters>>("wall-filter", {});
  return {
    ...defaults,
    ...previous,
    types:
      previous.types === "TV,WEB" ? "TV" : previous.types || defaults.types,
  };
}

const sizeFor = (columns: number) => columns ? Math.ceil(24 / columns) * columns : 0;

// 海报墙现在停在哪一屏：筛选、视图、星期、页码，以及按栅格列数定的每页张数。
// 页码和每页张数放在一起，是因为列数一变要把页码换算到新的张数上。
export function useWallSelection() {
  const [filters, setFilters] = useState<Filters>(initialFilters);
  const [page, setPage] = useState(() =>
    Math.max(1, Number(safeSessionGet("wall-v3-page")) || 1),
  );
  const [view, setView] = useState<View>(initialView);
  const [weekday, setWeekday] = useState(() => {
    const saved = Number(safeSessionGet("wall-weekday"));
    return Number.isInteger(saved) && saved >= 1 && saved <= 7 ? saved : 0;
  });
  // 直达链接从该视图第一页开始，随后把地址栏还原成 #/wall；海报墙已打开时也生效。
  useEffect(() => {
    const follow = () => {
      const search = new URLSearchParams(location.hash.split("?")[1] || "");
      const asked = search.get("view");
      if (asked !== "airing" && asked !== "season") return;
      // 首页「Bangumi 在看」片架直达：只看这一类收藏。
      const mark = search.get("bangumi");
      if (mark && mark in bangumiFilters) setFilters((f) => ({ ...f, bangumi: mark }));
      setView(asked);
      setPage(1);
      safeSessionRemove("wall-scroll");
      history.replaceState(null, "", location.pathname + location.search + "#/wall");
    };
    follow();
    addEventListener("hashchange", follow);
    return () => removeEventListener("hashchange", follow);
  }, []);
  const grid = useRef<HTMLDivElement>(null);
  const previousSize = useRef(Number(safeSessionGet("wall-page-size")) || 24);
  const [columns, setColumns] = useState(0);
  useLayoutEffect(() => {
    const element = grid.current!;
    function measure() {
      const columns = getComputedStyle(element).gridTemplateColumns.split(/\s+/).length;
      const size = sizeFor(columns);
      const before = previousSize.current;
      if (size !== before) {
        setPage((current) => Math.floor(((current - 1) * before) / size) + 1);
      }
      previousSize.current = size;
      safeSessionSet("wall-page-size", String(size));
      setColumns(columns);
    }
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(element);
    return () => observer.disconnect();
  }, []);
  function update(change: Partial<Filters>) {
    setFilters((old) => ({ ...old, ...change }));
    setPage(1);
    safeSessionRemove("wall-scroll");
  }
  function switchView(next: View) {
    if (next === view) return;
    setView(next);
    setPage(1);
    safeSessionRemove("wall-scroll");
  }
  function pickWeekday(next: number) {
    setWeekday(next);
    setPage(1);
    safeSessionRemove("wall-scroll");
  }
  function resetFilters() {
    update(defaults);
    if (weekday !== 0) {
      pickWeekday(0);
    }
  }
  return {
    filters,
    page,
    view,
    weekday,
    grid,
    columns,
    pageSize: sizeFor(columns),
    setPage,
    update,
    switchView,
    pickWeekday,
    resetFilters,
  };
}
