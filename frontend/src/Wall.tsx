import React, { useEffect, useLayoutEffect, useRef, useState } from "react";
import {
  api,
  BANGUMI_LABELS,
  Cover,
  Empty,
  go,
  Icon,
  Notice,
  params,
  quarterMonths,
  quarterNow,
  quarters,
  safeSessionGet,
  safeSessionRemove,
  safeSessionSet,
  sourceRibbon,
  SourceTier,
  yearNow,
} from "./ui";
import type { WallCard, WallPage } from "./api/types";
import "./poster-badges.css";
import "./wall.css";
import { flushSync } from "react-dom";
import { pollTimeout } from "./polling";

const types: Record<string, string> = {
  TV: "TV",
  WEB: "WEB",
  Movie: "剧场版",
  OVA: "OVA",
};
const regions: Record<string, string> = {
  ALL: "全部地区",
  JP: "日本",
  CN: "中国",
  HK: "中国香港",
  TW: "中国台湾",
  KR: "韩国",
  US: "美国",
  GB: "英国",
  FR: "法国",
  CA: "加拿大",
  OTHER: "其他地区",
  UNKNOWN: "地区未标注",
};
const sorts = [
  ["date_desc", "首播时间 · 最新"],
  ["date_asc", "首播时间 · 最早"],
  ["score_desc", "评分 · 高到低"],
  ["score_asc", "评分 · 低到高"],
  ["votes_desc", "评分人数 · 最多"],
];
const sourceTiers: Record<string, string> = {
  all: "全部",
  bd: "BD 压制源",
  web: "WEB 源",
  unknown: "已入库（未区分片源）",
  none: "未入库",
};
// Bangumi 收藏筛选：连了 Bangumi 账号才出现。
const bangumiFilters: Record<string, string> = {
  all: "全部",
  any: "已收藏",
  watching: "在看",
  wish: "想看",
  done: "看过",
  on_hold: "搁置",
  dropped: "抛弃",
  none: "未收藏",
};
const defaults = {
  year: yearNow,
  months: quarterMonths(quarterNow),
  region: "JP",
  types: "TV",
  score_min: "",
  score_max: "",
  votes_min: "",
  sort: "date_desc",
  downloaded: "all",
  source_tier: "all",
  bangumi: "all",
};
type Filters = typeof defaults;
type View = "season" | "airing";
const weekdays = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"];
// 「今天」以服务器为准（它所在的时区，演示模式下还会随可调时钟走），和追番页一致；
// 第一页回来之前先用浏览器的星期顶上。
const browserWeekday = () => ((new Date().getDay() + 6) % 7) + 1;

// #/wall?view=airing 是从追番页等入口直达“当季在播”的链接。
function initialView(): View {
  const asked = new URLSearchParams(location.hash.split("?")[1] || "").get("view");
  if (asked === "airing" || asked === "season") return asked;
  return safeSessionGet("wall-view") === "airing" ? "airing" : "season";
}
// 当季在播（AiringPage）比年度海报墙多几个字段，这里只读两者共有的部分。
type Load = { path: string; data?: WallPage; error?: string };

// Reopening a recently viewed, complete result should not need a network round trip.
// A page younger than FRESH_MS is shown as it is; an older one (up to KEEP_MS) is shown
// at once and quietly replaced when the server answers.
const FRESH_MS = 60_000;
const KEEP_MS = 10 * 60_000;
const pages = new Map<string, { data: WallPage; at: number }>();
const requests = new Map<string, { gen: number; promise: Promise<WallPage> }>();
const wallListeners = new Set<() => void>();
let cacheGen = 0;
// The Plex snapshot the cached pages were drawn from. A newer one changes their badges.
let plexSeen = 0;

function cachedPage(path: string) {
  const saved = pages.get(path);
  if (saved && saved.at + KEEP_MS < Date.now()) {
    pages.delete(path);
    return undefined;
  }
  return saved;
}

function keepPage(path: string, data: WallPage) {
  const stamp = Number(data.plex?.updated || 0);
  if (stamp && stamp !== plexSeen) {
    if (plexSeen) pages.clear();
    plexSeen = stamp;
  }
  // A Plex read in progress does not make the page wrong: it shows the last complete
  // snapshot, and the page is replaced once a newer one arrives (see above).
  if (data.status !== "ready" || data.syncing || data.plex?.state === "error") return;
  pages.delete(path);
  pages.set(path, { data, at: Date.now() });
  if (pages.size > 48) pages.delete(pages.keys().next().value!);
}

// Read a page the user is likely to open next (the neighbouring season) ahead of time.
function prefetchPage(path: string) {
  const saved = cachedPage(path);
  if ((saved && saved.at + FRESH_MS > Date.now()) || requests.has(path)) return;
  const gen = cacheGen;
  fetchPage(path, gen).then(
    (data) => {
      if (gen === cacheGen) keepPage(path, data);
    },
    () => {},
  );
}

function clearWallCache(broadcast = false) {
  cacheGen += 1;
  pages.clear();
  requests.clear();
  if (broadcast) {
    try {
      localStorage.setItem("hoshi:wall-cache-gen", String(Date.now()));
    } catch {
      // 存储不可用时只是其他标签页收不到通知，本页缓存已经清空。
    }
  }
  wallListeners.forEach((fn) => fn());
}

window.addEventListener("plex-library-changed", () => clearWallCache(true));
window.addEventListener("hoshi:tracking-changed", () => clearWallCache(true));
window.addEventListener("hoshi:bangumi-changed", () => clearWallCache(true));
// 换了海报语言，记下的几页海报都不对了。
window.addEventListener("hoshi:settings-changed", () => clearWallCache(true));
window.addEventListener("storage", (event) => {
  if (event.key === "hoshi:wall-cache-gen") clearWallCache(false);
});

export function invalidateWallPages() {
  clearWallCache(true);
}

function fetchPage(path: string, gen: number) {
  const pending = requests.get(path);
  if (pending && pending.gen === gen) return pending.promise;
  const entry = {
    gen,
    promise: api<WallPage>(path).finally(() => {
      if (requests.get(path)?.gen === gen) requests.delete(path);
    }),
  };
  requests.set(path, entry);
  return entry.promise;
}

function useWallPage(path: string) {
  const [view, choose] = useState<Load>({ path: "" });
  const [attempt, retry] = useState(0);
  const [cacheEpoch, bumpEpoch] = useState(0);
  const forceNext = useRef(false);
  useEffect(() => {
    const onInvalidate = () => bumpEpoch((n) => n + 1);
    wallListeners.add(onInvalidate);
    return () => {
      wallListeners.delete(onInvalidate);
    };
  }, []);
  useEffect(() => {
    if (!path) return;
    let alive = true;
    let stop = () => {};
    const forced = forceNext.current;
    forceNext.current = false;
    const saved = forced ? undefined : cachedPage(path);
    if (saved) {
      choose({ path, data: saved.data });
      if (
        saved.at + FRESH_MS > Date.now() &&
        !saved.data.plex?.syncing &&
        !saved.data.posters_pending
      )
        return;
    }
    async function read(force = false) {
      const gen = cacheGen;
      try {
        const data = await fetchPage(path + (force ? "&refresh=true" : ""), gen);
        if (gen !== cacheGen) {
          if (alive) read(false);
          return;
        }
        keepPage(path, data);
        if (!alive) return;
        choose({ path, data });
        if (data.syncing || data.status === "syncing" || data.plex?.syncing)
          stop = pollTimeout(read, data.plex?.syncing && !data.syncing ? 1500 : 600);
        // 有海报还在后台按海报语言查：过一会儿再取，查到的就换上。
        else if (data.posters_pending) stop = pollTimeout(read, 2000);
      } catch (error) {
        // Already showing a cached page: keep it rather than replacing it with an error.
        if (alive && gen === cacheGen && !saved)
          choose({ path, error: (error as Error).message });
      }
    }
    read(
      forced ||
        (attempt > 0 &&
          view.path === path &&
          !!(
            view.error ||
            view.data?.status === "error" ||
            view.data?.status === "stale"
          )),
    );
    return () => {
      alive = false;
      stop();
    };
  }, [path, attempt, cacheEpoch]);
  return {
    result: view.path === path ? view : { path, data: cachedPage(path)?.data },
    retry: () => {
      cacheGen += 1;
      pages.clear();
      requests.clear();
      forceNext.current = true;
      retry((n) => n + 1);
    },
  };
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

function Pagination({
  current,
  count,
  select,
}: {
  current: number;
  count: number;
  select: (page: number) => void;
}) {
  const [input, setInput] = useState("");
  const start = Math.max(1, Math.min(current - 4, count - 9));
  const numbers = Array.from(
    { length: Math.min(count, 10) },
    (_, i) => i + start,
  );
  return (
    <nav className="wall-pagination" aria-label="海报墙分页">
      {count > 0 && (
        <>
          <button
            aria-label="第一页"
            disabled={current === 1}
            onClick={() => select(1)}
          >
            «
          </button>
          <button
            aria-label="上一页"
            disabled={current === 1}
            onClick={() => select(current - 1)}
          >
            ‹
          </button>
          {numbers.map((n) => (
            <button
              key={n}
              aria-label={"第 " + n + " 页"}
              aria-current={current === n ? "page" : undefined}
              onClick={() => select(n)}
            >
              {n}
            </button>
          ))}
          <button
            aria-label="下一页"
            disabled={current === count}
            onClick={() => select(current + 1)}
          >
            ›
          </button>
          <button
            aria-label="最后一页"
            disabled={current === count}
            onClick={() => select(count)}
          >
            »
          </button>
          <form
            onSubmit={(e) => {
              e.preventDefault();
              const n = Number(input);
              if (Number.isInteger(n) && n >= 1 && n <= count) {
                select(n);
                setInput("");
              }
            }}
          >
            <input
              aria-label="跳转页码"
              title="输入页码，按回车跳转"
              type="number"
              min={1}
              max={count}
              step={1}
              required
              value={input}
              onChange={(e) => setInput(e.target.value)}
            />
            <button type="submit">跳转</button>
          </form>
        </>
      )}
      <span aria-live="polite">
        {count > 0 ? `第 ${current} / ${count} 页` : "共 0 页"}
      </span>
    </nav>
  );
}

const monthOf = (date: string) => date.slice(5);

function libraryRibbonLabel(subject: WallCard): {
  text: string;
  tone: SourceTier;
  detail: string;
} {
  const ribbon = sourceRibbon(subject.library_source, subject.library_source_reason);
  const countNote =
    subject.type === "Movie"
      ? ""
      : subject.library_source_count && subject.library_source_count > 0
        ? ` · ${subject.library_source_count} 集`
        : subject.plex_count && subject.plex_count > 0
          ? ` · Plex 在库 ${subject.plex_count} 集`
          : subject.archive_badge?.published
            ? ` · 本地已入库 ${subject.archive_badge.published} 集`
            : "";
  return { ...ribbon, detail: ribbon.detail + countNote };
}

function archiveCornerBadge(subject: WallCard): { text: string; tone: string } | null {
  const badge = subject.archive_badge;
  if (!badge) return null;
  const pub = Number(badge.published || 0);
  const total = Number(badge.total || 0);
  const inLibrary = Boolean(subject.in_library || subject.plex_downloaded);
  switch (badge.lifecycle) {
    case "tracking":
      return { text: `追更 ${pub}/${total}`, tone: "tracking" };
    case "aired":
      return { text: "已完结", tone: "aired" };
    case "archived":
      return inLibrary ? null : { text: "已归档", tone: "archived" };
    default:
      return inLibrary ? null : { text: `片单 ${pub}/${total}`, tone: "collecting" };
  }
}

export function Wall() {
  const [filters, setFilters] = useState<Filters>(initialFilters);
  const [page, setPage] = useState(() =>
    Math.max(1, Number(safeSessionGet("wall-v3-page")) || 1),
  );
  const [view, setView] = useState<View>(initialView);
  const [weekday, setWeekday] = useState(() => {
    const saved = Number(safeSessionGet("wall-weekday"));
    return Number.isInteger(saved) && saved >= 1 && saved <= 7 ? saved : 0;
  });
  const airing = view === "airing";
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
  const [showFilters, setShowFilters] = useState(false);
  const filterPanel = useRef<HTMLElement>(null);
  const filterToggle = useRef<HTMLButtonElement>(null);
  const sheetDrag = useRef<{
    y: number;
    time: number;
    active: boolean;
  } | null>(null);
  const [dragOffset, setDragOffset] = useState(0);
  // 氛围背景：取当前（或悬停中）海报的颜色铺在页面顶部，两层交叉淡入。
  const [ambient, setAmbient] = useState<{ src: string; id: number }[]>([]);
  const showAmbient = (src?: string | null) =>
    src &&
    setAmbient((list) =>
      list[list.length - 1]?.src === src
        ? list
        : [...list.slice(-1), { src, id: (list[list.length - 1]?.id || 0) + 1 }],
    );
  const grid = useRef<HTMLDivElement>(null);
  const previousSize = useRef(Number(safeSessionGet("wall-page-size")) || 24);
  const [pageSize, setPageSize] = useState(0);
  useLayoutEffect(() => {
    const element = grid.current!;
    function measure() {
      const columns = getComputedStyle(element).gridTemplateColumns.split(/\s+/).length;
      const size = Math.ceil(24 / columns) * columns;
      const before = previousSize.current;
      if (size !== before) {
        setPage((current) => Math.floor(((current - 1) * before) / size) + 1);
      }
      previousSize.current = size;
      safeSessionSet("wall-page-size", String(size));
      setPageSize(size);
    }
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(element);
    return () => observer.disconnect();
  }, []);
  const scoreMin = filters.score_min.trim();
  const scoreMax = filters.score_max.trim();
  const votesMin = filters.votes_min.trim();
  const scoreMinNum = scoreMin === "" ? null : Number(scoreMin);
  const scoreMaxNum = scoreMax === "" ? null : Number(scoreMax);
  const votesMinNum = votesMin === "" ? null : Number(votesMin);
  const filterWarning =
    (scoreMinNum !== null && (!Number.isFinite(scoreMinNum) || scoreMinNum < 0 || scoreMinNum > 10)) ||
    (scoreMaxNum !== null && (!Number.isFinite(scoreMaxNum) || scoreMaxNum < 0 || scoreMaxNum > 10))
      ? "评分筛选需在 0 至 10 之间"
      : scoreMinNum !== null && scoreMaxNum !== null && scoreMinNum > scoreMaxNum
        ? "最低评分不能高于最高评分"
        : votesMinNum !== null && (!Number.isInteger(votesMinNum) || votesMinNum < 0)
          ? "最低评分人数需为非负整数"
          : "";
  const query =
    pageSize && !filterWarning
      ? airing
        ? "/discovery/airing?" +
          params({
            types: filters.types,
            region: filters.region,
            score_min: scoreMin,
            score_max: scoreMax,
            votes_min: votesMin,
            sort: filters.sort,
            downloaded: filters.downloaded,
            source_tier: filters.source_tier,
            bangumi: filters.bangumi,
            weekday: weekday || "",
            limit: pageSize,
            page,
          })
        : seasonPath(filters, page)
      : "";
  function seasonPath(f: Filters, n: number) {
    return (
      "/discovery?" +
      params({
        ...f,
        score_min: scoreMin,
        score_max: scoreMax,
        votes_min: votesMin,
        limit: pageSize,
        page: n,
      })
    );
  }
  const { result, retry } = useWallPage(query);
  const { data, error } = result;
  const [settled, setSettled] = useState<WallPage | null>(null);
  useEffect(() => {
    if (data && (data.items?.length || data.status === "ready")) setSettled(data);
  }, [data]);
  // 翻页、切星期、改筛选时，新的一页回来之前先留着上一屏（稍后变暗），不闪成骨架屏；
  // 骨架屏只在还没有任何内容可显示时出现。
  const activeData = data ?? (!error && query ? settled ?? undefined : undefined);
  const paging = !data && !error && Boolean(activeData);
  const totalPages = (activeData?.complete ? activeData.total_pages : 0) ?? 0;
  // 只有「当季在播」的 AiringPage 带这个字段，季度视图的 WallPage 没有。
  const servedWeekday =
    activeData && "today_weekday" in activeData ? activeData.today_weekday : undefined;
  const todayWeekday = typeof servedWeekday === "number" ? servedWeekday : browserWeekday();
  useEffect(() => {
    safeSessionSet("wall-v3-filter", JSON.stringify(filters));
    safeSessionSet("wall-v3-page", String(page));
    safeSessionSet("wall-view", view);
    safeSessionSet("wall-weekday", String(weekday));
  }, [filters, page, view, weekday]);
  useEffect(() => {
    if (!data?.items?.length) return;
    const position = safeSessionGet("wall-scroll");
    if (position) {
      window.scrollTo(0, Number(position));
      safeSessionRemove("wall-scroll");
    }
  }, [data]);
  useEffect(() => {
    if (!showFilters) {
      setDragOffset(0);
      sheetDrag.current = null;
      return;
    }
    const onKey = (event: KeyboardEvent) => {
      if (event.key === "Escape") setShowFilters(false);
    };
    const onOutside = (event: PointerEvent) => {
      const target = event.target as Node | null;
      if (!target) return;
      if (
        filterPanel.current?.contains(target) ||
        filterToggle.current?.contains(target)
      ) {
        return;
      }
      setShowFilters(false);
    };
    addEventListener("keydown", onKey);
    document.addEventListener("pointerdown", onOutside);
    return () => {
      removeEventListener("keydown", onKey);
      document.removeEventListener("pointerdown", onOutside);
    };
  }, [showFilters]);
  function onSheetTouchStart(event: React.TouchEvent<HTMLElement>) {
    if (window.innerWidth > 760 || event.touches.length !== 1) return;
    const panel = filterPanel.current;
    if (!panel) return;
    const target = event.target as HTMLElement | null;
    const inHeader = Boolean(
      target?.closest(".wall-filters-handle, .wall-filters-head"),
    );
    if (!inHeader && panel.scrollTop > 0) return;
    sheetDrag.current = {
      y: event.touches[0].clientY,
      time: performance.now(),
      active: false,
    };
  }
  function onSheetTouchMove(event: React.TouchEvent<HTMLElement>) {
    const drag = sheetDrag.current;
    if (!drag || event.touches.length !== 1) return;
    const delta = event.touches[0].clientY - drag.y;
    if (delta <= 0) {
      if (drag.active) setDragOffset(0);
      return;
    }
    const panel = filterPanel.current;
    if (!drag.active && panel && panel.scrollTop > 0) {
      sheetDrag.current = null;
      return;
    }
    if (delta > 6) {
      drag.active = true;
      setDragOffset(delta);
    }
  }
  function onSheetTouchEnd() {
    const drag = sheetDrag.current;
    sheetDrag.current = null;
    if (!drag || !drag.active) {
      setDragOffset(0);
      return;
    }
    const elapsed = Math.max(1, performance.now() - drag.time);
    const velocity = dragOffset / elapsed;
    if (dragOffset > 64 || (dragOffset > 28 && velocity > 0.45)) {
      setDragOffset(0);
      setShowFilters(false);
    } else {
      setDragOffset(0);
    }
  }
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
  const months = filters.months.split(",").filter(Boolean).map(Number);
  const pickedTypes = filters.types.split(",");
  const quarter = quarters.findIndex(
    (_, i) => filters.months === quarterMonths(i),
  );
  const year = Number(filters.year);
  // A whole quarter moves by quarter; any other month selection moves by year.
  function step(delta: number) {
    const target =
      quarter >= 0
        ? { at: year * 4 + quarter + delta, months: "" }
        : { at: (year + delta) * 4, months: filters.months };
    const next = Math.floor(target.at / 4);
    if (next < 1900 || next > yearNow + 1) return;
    const apply = () =>
      update({
        year: next,
        months: quarter >= 0 ? quarterMonths(target.at - next * 4) : target.months,
      });
    // 切季时标题按方向滑入，不支持 View Transitions 的浏览器直接切换。
    const doc = document as Document & { startViewTransition?: (cb: () => void) => unknown };
    if (!doc.startViewTransition || matchMedia("(prefers-reduced-motion: reduce)").matches) return apply();
    document.documentElement.dataset.step = delta > 0 ? "next" : "prev";
    doc.startViewTransition(() => flushSync(apply));
  }
  const unit = quarter >= 0 ? "季" : "年";
  const isNow = year === yearNow && quarter === quarterNow;
  // 这一季读完后趁空把同一年的上一季、下一季也读好，点箭头切季时直接换上。
  // 跨年的不预读：没打开过的年份，服务器可能会因此开始同步一整年的目录。
  const pageReady = data?.status === "ready" && !data.syncing;
  useEffect(() => {
    if (airing || quarter < 0 || !query || !pageReady) return;
    const timer = setTimeout(() => {
      for (const next of [quarter + 1, quarter - 1]) {
        if (next >= 0 && next < 4)
          prefetchPage(seasonPath({ ...filters, months: quarterMonths(next) }, 1));
      }
    }, 400);
    return () => clearTimeout(timer);
  }, [query, pageReady]);
  const narrowed: [string, Partial<Filters>][] = [];
  const restore = (...keys: (keyof Filters)[]) =>
    Object.fromEntries(keys.map((k) => [k, defaults[k]])) as Partial<Filters>;
  if (filters.region !== defaults.region)
    narrowed.push([regions[filters.region] || filters.region, restore("region")]);
  if (filters.types !== defaults.types)
    narrowed.push([
      pickedTypes.map((t) => types[t] || t).join("、"),
      restore("types"),
    ]);
  if (filters.downloaded !== "all")
    narrowed.push([
      filters.downloaded === "yes" ? "Plex 已下载" : "Plex 未下载",
      restore("downloaded"),
    ]);
  if (filters.source_tier !== "all")
    narrowed.push([
      sourceTiers[filters.source_tier] || filters.source_tier,
      restore("source_tier"),
    ]);
  if (filters.bangumi !== "all")
    narrowed.push([
      "Bangumi " + (bangumiFilters[filters.bangumi] || filters.bangumi),
      restore("bangumi"),
    ]);
  if (filters.score_min || filters.score_max)
    narrowed.push([
      `评分 ${filters.score_min || "0"}–${filters.score_max || "10"}`,
      restore("score_min", "score_max"),
    ]);
  if (filters.votes_min)
    narrowed.push([`评分人数 ≥ ${filters.votes_min}`, restore("votes_min")]);
  const preview = !activeData?.items?.length && !!activeData?.preview_items?.length;
  const cards = preview
    ? activeData!.preview_items
    : activeData?.items || [];
  const firstPoster = cards[0]?.poster;
  useEffect(() => {
    showAmbient(firstPoster);
  }, [firstPoster]);
  const waiting =
    !error &&
    !cards.length &&
    (!activeData || activeData.syncing || activeData.status === "syncing");
  return (
    <section className="wall-view">
      <div className="wall-ambient" aria-hidden="true">
        {ambient.map((a) => (
          <img key={a.id} src={a.src} alt="" />
        ))}
      </div>
      <header className="wall-heading">
        <div className="wall-season">
          <h1>新番海报墙</h1>
          {airing ? (
            <>
            <div className="wall-stepper wall-airing-title">
              <p title="数据来自 Bangumi 每日放送">
                <b>当季在播</b>
              </p>
            </div>
            <div className="segments wall-weekdays" role="group" aria-label="放送星期">
              <button
                type="button"
                className={weekday ? "" : "chosen"}
                aria-pressed={!weekday}
                onClick={() => pickWeekday(0)}
              >
                全部
              </button>
              {weekdays.map((label, i) => (
                <button
                  key={label}
                  type="button"
                  className={
                    (weekday === i + 1 ? "chosen" : "") +
                    (todayWeekday === i + 1 ? " is-today" : "")
                  }
                  aria-pressed={weekday === i + 1}
                  // 今天只靠字色标出来，按钮宽度和其他几天一样；读屏会读出「当前日期」。
                  aria-current={todayWeekday === i + 1 ? "date" : undefined}
                  onClick={() => pickWeekday(i + 1)}
                >
                  {label}
                </button>
              ))}
            </div>
            </>
          ) : (
          <div className="wall-stepper">
            <button
              className="quiet icon-btn"
              aria-label={"上一" + unit}
              title={"上一" + unit}
              onClick={() => step(-1)}
            >
              <Icon name="left" size={20} />
            </button>
            <p aria-live="polite">
              <b>{filters.year}</b>
              <span>
                {quarter >= 0
                  ? quarters[quarter]
                  : months.length
                    ? months.join("、") + " 月"
                    : "全年"}
              </span>
            </p>
            <button
              className="quiet icon-btn"
              aria-label={"下一" + unit}
              title={"下一" + unit}
              onClick={() => step(1)}
            >
              <Icon name="right" size={20} />
            </button>
            {!isNow && (
              <button
                className="textbtn"
                onClick={() =>
                  update({ year: yearNow, months: quarterMonths(quarterNow) })
                }
              >
                回到本季
              </button>
            )}
          </div>
          )}
        </div>
        <div className="segments wall-mode" role="group" aria-label="海报墙视图">
          <button
            type="button"
            className={airing ? "" : "chosen"}
            aria-pressed={!airing}
            onClick={() => switchView("season")}
          >
            按季浏览
          </button>
          <button
            type="button"
            className={airing ? "chosen" : ""}
            aria-pressed={airing}
            onClick={() => switchView("airing")}
          >
            <Icon name="calendar" size={14} />
            当季在播
          </button>
        </div>
        <div className="wall-tools">
          <span className="wall-count">
            {regions[filters.region] || filters.region}
            {data?.complete && (
              <>
                {" · "}
                <b>{data.total}</b> 部
              </>
            )}
          </span>
          <label>
            排序{" "}
            <select
              aria-label="排序"
              value={filters.sort}
              onChange={(e) => update({ sort: e.target.value })}
            >
              {sorts.map(([k, t]) => (
                <option key={k} value={k}>
                  {t}
                </option>
              ))}
            </select>
          </label>
          <button
            ref={filterToggle}
            type="button"
            className="wall-filter-toggle"
            aria-expanded={showFilters}
            aria-controls="wall-filters"
            onClick={() => {
              // 筛选浮层贴在视口顶部：先把海报墙滚到位，免得它盖在主视觉上。
              if (!showFilters)
                document.querySelector(".spotlight ~ .wall-view")?.scrollIntoView();
              setShowFilters((open) => !open);
            }}
          >
            <Icon name="filter" size={16} />
            筛选条件
            {narrowed.length > 0 && <i>{narrowed.length}</i>}
          </button>
        </div>
      </header>
      <div className="wall-layout">
        <div className="wall-catalog">
          {narrowed.length > 0 && (
            <div className="wall-narrowed" role="group" aria-label="已加的筛选">
              {narrowed.map(([label, reset]) => (
                <button
                  key={label}
                  title="移除此筛选"
                  aria-label={"移除筛选 " + label}
                  onClick={() => update(reset)}
                >
                  {label}
                  <Icon name="close" size={13} />
                </button>
              ))}
            </div>
          )}
          <div aria-live="polite">
            <Notice
              tone={
                error || data?.status === "error"
                  ? "error"
                  : filterWarning || data?.status === "stale"
                    ? "warn"
                    : "info"
              }
            >
              {filterWarning ||
                error ||
                (data?.message
                  ? data.message +
                    (data.progress?.total
                      ? " · " + data.progress.read + " / " + data.progress.total
                      : "") +
                    (preview ? " · 以下为已同步条目预览" : "")
                  : "")}
            </Notice>
            {(error ||
              data?.status === "error" ||
              (data?.status === "stale" && !data.syncing)) && (
              <button
                className="wall-reload"
                onClick={() => {
                  setPage(1);
                  retry();
                }}
              >
                <Icon name="refresh" size={16} />
                重新加载
              </button>
            )}
          </div>
          <div
            className={"posters wall-posters" + (paging ? " is-paging" : "")}
            ref={grid}
            aria-busy={waiting || paging}
          >
            {cards.map((subject) => {
              const date: string = subject.date || "";
              return (
                <button
                  key={subject.subject_id}
                  className="poster"
                  title={subject.title}
                  onMouseEnter={() => showAmbient(subject.poster)}
                  onFocus={() => showAmbient(subject.poster)}
                  onClick={() => {
                    safeSessionSet("wall-scroll", String(scrollY));
                    go("/subjects/" + subject.subject_id);
                  }}
                >
                  <div className="posterart">
                    <Cover
                      src={subject.poster}
                      fallback={subject.poster_fallback}
                      alt={subject.title}
                    />
                    <span className="format">
                      {types[subject.type ?? ""] || subject.type}
                    </span>
                    {subject.bangumi && (
                      <span
                        className={"bgm-mark bgm-" + subject.bangumi}
                        title={"Bangumi 收藏：" + BANGUMI_LABELS[subject.bangumi]}
                      >
                        {BANGUMI_LABELS[subject.bangumi]}
                      </span>
                    )}
                    {(() => {
                      // 右上角从上往下：片源胶囊（BD / WEB / BD/WEB），再是片单状态。
                      const corner = archiveCornerBadge(subject);
                      const plex = Boolean(subject.plex_downloaded);
                      const ribbon =
                        plex || subject.in_library ? libraryRibbonLabel(subject) : null;
                      const label = !ribbon
                        ? ""
                        : plex
                          ? subject.type === "Movie"
                            ? "Plex 已下载此电影"
                            : "Plex 已下载本季度 " + subject.plex_count + " 集"
                          : "本地片库";
                      const descId = "plex-src-" + subject.subject_id;
                      // 片源还没认出来时不贴胶囊，入库这件事只留给读屏。
                      const pill = !ribbon ? null : !ribbon.text ? (
                        <span className="sr-only">{label + "：" + ribbon.detail}</span>
                      ) : plex ? (
                        <>
                          <span
                            className={"source-pill source-pill-" + ribbon.tone + " plex-check"}
                            role="img"
                            aria-label={label}
                            aria-describedby={descId}
                            title={label + " · " + ribbon.detail}
                          >
                            {ribbon.text}
                          </span>
                          <span id={descId} className="sr-only">
                            片源：{ribbon.detail}
                          </span>
                        </>
                      ) : (
                        <span
                          className={"source-pill source-pill-" + ribbon.tone + " library-check"}
                          role="img"
                          aria-label={label + "：" + ribbon.detail}
                          title={label + "：" + ribbon.detail}
                        >
                          {ribbon.text}
                        </span>
                      );
                      if (!pill && !corner) return null;
                      return (
                        <span className="poster-corner">
                          {pill}
                          {corner && (
                            <span
                              className={"archive-badge archive-badge-" + corner.tone}
                              title={"片单状态：" + corner.text}
                            >
                              {corner.text}
                            </span>
                          )}
                        </span>
                      );
                    })()}
                    {subject.plex_downloaded && subject.plex_watched ? (
                      <span className="watch-chip">
                        {subject.plex_watched >= (subject.plex_count || 0)
                          ? "已看完"
                          : `已看 ${subject.plex_watched} 集`}
                      </span>
                    ) : null}
                  </div>
                  <div className="postertext">
                    <h3>{subject.title}</h3>
                    <div className="posterfacts">
                      <div className="rating">
                        <strong className={subject.score == null ? "none" : ""}>
                          {subject.score == null
                            ? "暂无评分"
                            : "★ " + Number(subject.score).toFixed(1)}
                        </strong>
                        {(subject.votes ?? 0) > 0 && (
                          <span title="Bangumi 评分人数">
                            {Number(subject.votes).toLocaleString()} 人
                          </span>
                        )}
                      </div>
                      <div
                        className="meta"
                        title={airing ? "每周放送日 · 首播日期" : "首播日期"}
                      >
                        {airing
                          ? [
                              weekdays[Number(subject.weekday) - 1],
                              date
                                ? date.startsWith(yearNow + "-")
                                  ? monthOf(date)
                                  : date
                                : "",
                            ]
                              .filter(Boolean)
                              .join(" · ") || "未定"
                          : date
                            ? date.startsWith(filters.year + "-")
                              ? monthOf(date)
                              : date
                            : "未定"}
                      </div>
                    </div>
                  </div>
                </button>
              );
            })}
            {/* 不满一页（比如某天只有几部在播）时用隐形格子补齐，下方空间和页码位置与满页一致。 */}
            {cards.length > 0 &&
              cards.length < pageSize &&
              Array.from({ length: pageSize - cards.length }, (_, i) => (
                <div key={"filler-" + i} className="poster-filler" aria-hidden="true" />
              ))}
            {waiting &&
              Array.from({ length: pageSize || 12 }, (_, i) => (
                <div key={i} className="poster-skeleton" aria-hidden="true">
                  <div />
                  <i />
                  <i />
                </div>
              ))}
          </div>
          {waiting && <p className="sr-only">正在读取年度目录…</p>}
          {activeData?.status === "ready" && !cards.length && (
            <Empty>
              {filters.downloaded !== "all" && activeData.plex?.state !== "ready"
                ? (activeData.plex?.message || "正在读取 Plex 媒体库")
                : "当前筛选范围内没有作品。"}
              <button onClick={resetFilters}>重置筛选</button>
            </Empty>
          )}
          {/* 只有一页时也留着页码；翻页不动滚动位置，看到哪就停在哪。 */}
          {totalPages > 0 && cards.length > 0 && (
            <Pagination
              count={totalPages}
              current={data?.complete ? data.page : page}
              select={setPage}
            />
          )}
        </div>
        {showFilters && (
          <div className="wall-veil" onClick={() => setShowFilters(false)} />
        )}
        <aside
          ref={filterPanel}
          id="wall-filters"
          className={
            "wall-filters" +
            (showFilters ? " is-open" : "") +
            (dragOffset > 0 ? " is-dragging" : "")
          }
          style={
            dragOffset > 0
              ? { transform: `translateY(${dragOffset}px)` }
              : undefined
          }
          aria-label="海报筛选"
          onTouchStart={onSheetTouchStart}
          onTouchMove={onSheetTouchMove}
          onTouchEnd={onSheetTouchEnd}
          onTouchCancel={onSheetTouchEnd}
        >
          <div className="wall-filters-handle" aria-hidden="true">
            <span />
          </div>
          <div className="wall-filters-head">
            <h2>
              筛选条件
              {activeData?.complete && (
                <small className="wall-filters-total">
                  {" "}
                  · {activeData.total} 部
                </small>
              )}
            </h2>
            <div className="wall-filters-actions">
              <button className="textbtn" onClick={resetFilters}>
                重置筛选
              </button>
              <button
                type="button"
                className="quiet icon-btn wall-filters-close"
                aria-label="收起筛选"
                onClick={() => setShowFilters(false)}
              >
                <Icon name="close" size={16} />
              </button>
            </div>
          </div>
          {!airing && (
          <>
          <label className="wall-field">
            年份
            <select
              aria-label="年份"
              value={filters.year}
              onChange={(e) => update({ year: Number(e.target.value) })}
            >
              {Array.from(
                { length: yearNow - 1900 + 2 },
                (_, i) => yearNow + 1 - i,
              ).map((y) => (
                <option key={y}>{y}</option>
              ))}
            </select>
          </label>
          <fieldset>
            <legend>季度</legend>
            <div className="wall-options">
              <button
                className={!months.length ? "picked" : ""}
                aria-pressed={!months.length}
                onClick={() => update({ months: "" })}
              >
                全年
              </button>
              {quarters.map((q, i) => (
                <button
                  key={q}
                  className={quarter === i ? "picked" : ""}
                  aria-pressed={quarter === i}
                  onClick={() => update({ months: quarterMonths(i) })}
                >
                  {q}
                </button>
              ))}
            </div>
          </fieldset>
          <fieldset>
            <legend>月份</legend>
            <div className="wall-chips">
              {Array.from({ length: 12 }, (_, i) => i + 1).map((m) => (
                <label key={m} className="wall-chip">
                  <input
                    type="checkbox"
                    aria-label={m + " 月"}
                    checked={months.includes(m)}
                    onChange={(e) =>
                      update({
                        months: (e.target.checked
                          ? [...months, m]
                          : months.filter((x) => x !== m)
                        )
                          .sort((a, b) => a - b)
                          .join(","),
                      })
                    }
                  />
                  <span>{m}</span>
                </label>
              ))}
            </div>
          </fieldset>
          </>
          )}
          <fieldset>
            <legend>类型</legend>
            <div className="wall-types">
              {Object.entries(types).map(([key, label]) => (
                <label key={key} className="wall-chip">
                  <input
                    type="checkbox"
                    checked={pickedTypes.includes(key)}
                    onChange={(e) => {
                      const next = e.target.checked
                        ? [...pickedTypes, key]
                        : pickedTypes.filter((v) => v !== key);
                      if (next.length) update({ types: next.join(",") });
                    }}
                  />
                  <span>{label}</span>
                </label>
              ))}
            </div>
          </fieldset>
          <label className="wall-field">
            地区
            <select
              aria-label="地区"
              value={filters.region}
              onChange={(e) => update({ region: e.target.value })}
            >
              {Object.entries(regions).map(([code, name]) => (
                <option key={code} value={code}>
                  {name}
                </option>
              ))}
            </select>
          </label>
          <label className="wall-field">
            入库片源
            <select
              aria-label="入库片源"
              value={filters.source_tier}
              onChange={(e) => update({ source_tier: e.target.value })}
            >
              {Object.entries(sourceTiers).map(([code, name]) => (
                <option key={code} value={code}>
                  {name}
                </option>
              ))}
            </select>
          </label>
          <label className="wall-field">
            Plex 下载状态
            <select aria-label="Plex 下载状态" value={filters.downloaded}
              onChange={e => update({ downloaded: e.target.value })}>
              <option value="all">全部</option>
              <option value="yes" disabled={activeData?.plex?.state !== "ready"}>已下载</option>
              <option value="no" disabled={activeData?.plex?.state !== "ready"}>未下载</option>
            </select>
          </label>
          {(activeData?.bangumi_linked || filters.bangumi !== "all") && (
            <label className="wall-field">
              Bangumi 收藏
              <select
                aria-label="Bangumi 收藏"
                value={filters.bangumi}
                onChange={(e) => update({ bangumi: e.target.value })}
              >
                {Object.entries(bangumiFilters).map(([code, name]) => (
                  <option key={code} value={code}>
                    {name}
                  </option>
                ))}
              </select>
            </label>
          )}
          {activeData?.plex?.state === "unconfigured" && (
            <a className="plex-configure" href="#/settings?section=plex&panel=connection">连接 Plex 媒体服务器</a>
          )}
          {activeData?.plex && ["error", "syncing"].includes(activeData.plex.state) && (
            <div className="plex-filter-message" role="status">{activeData.plex.message}</div>
          )}
          <div className="wall-scores">
            {(
              [
                ["score_min", "最低评分"],
                ["score_max", "最高评分"],
                ["votes_min", "最低评分人数"],
              ] as const
            ).map(([key, label]) => (
              <label key={key} className="wall-field">
                {label}
                <input
                  aria-label={label}
                  type="number"
                  min="0"
                  max={key === "votes_min" ? undefined : 10}
                  step={key === "votes_min" ? 1 : 0.1}
                  placeholder="不限"
                  value={filters[key]}
                  onChange={(e) => update({ [key]: e.target.value })}
                />
              </label>
            ))}
          </div>
          {activeData?.updated_at && (
            <div className="footnote wall-updated">
              {airing ? "Bangumi 每日放送更新于" : "Bangumi 目录更新于"}{" "}
              {new Date(activeData.updated_at).toLocaleString("zh-CN", {
                hour12: false,
              })}
            </div>
          )}
        </aside>
      </div>
    </section>
  );
}
