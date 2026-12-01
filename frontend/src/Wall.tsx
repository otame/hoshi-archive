import React, { useEffect, useLayoutEffect, useRef, useState } from "react";
import {
  api,
  Cover,
  Data,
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
  yearNow,
} from "./ui";
import "./wall.css";
import { flushSync } from "react-dom";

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
};
type Filters = typeof defaults;
type Load = { path: string; data?: Data; error?: string };

// Reopening a recently viewed, complete result should not need a network round trip.
const pages = new Map<string, { data: Data; until: number }>();
window.addEventListener("plex-library-changed", () => pages.clear());
const requests = new Map<string, Promise<Data>>();
export function invalidateWallPages() {
  pages.clear();
}
function fetchPage(path: string) {
  const pending = requests.get(path);
  if (pending) return pending;
  const result = api(path).finally(() => requests.delete(path));
  requests.set(path, result);
  return result;
}

function useWallPage(path: string) {
  const [view, choose] = useState<Load>({ path: "" });
  const [attempt, retry] = useState(0);
  const forceNext = useRef(false);
  useEffect(() => {
    if (!path) return;
    let alive = true;
    let timer: ReturnType<typeof setTimeout>;
    const forced = forceNext.current;
    forceNext.current = false;
    const saved = forced ? undefined : pages.get(path);
    if (saved && saved.until > Date.now()) {
      choose({ path, data: saved.data });
      return;
    }
    async function read(force = false) {
      try {
        const data = await fetchPage(path + (force ? "&refresh=true" : ""));
        if (data.status === "ready" && !data.syncing && !data.plex?.syncing && data.plex?.state !== "error") {
          pages.delete(path);
          pages.set(path, { data, until: Date.now() + 60_000 });
          if (pages.size > 48) pages.delete(pages.keys().next().value!);
        }
        if (!alive) return;
        choose({ path, data });
        if (data.syncing || data.status === "syncing" || data.plex?.syncing)
          timer = setTimeout(read, data.plex?.syncing && !data.syncing ? 1500 : 600);
      } catch (error) {
        if (alive) choose({ path, error: (error as Error).message });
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
      clearTimeout(timer);
    };
  }, [path, attempt]);
  return {
    result: view.path === path ? view : { path, data: pages.get(path)?.data },
    retry: () => {
      pages.clear();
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
      {count > 1 && (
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

export function Wall() {
  const [filters, setFilters] = useState<Filters>(initialFilters);
  const [page, setPage] = useState(() =>
    Math.max(1, Number(safeSessionGet("wall-v3-page")) || 1),
  );
  const [showFilters, setShowFilters] = useState(false);
  // 氛围背景：取当前（或悬停中）海报的颜色铺在页面顶部，两层交叉淡入。
  const [ambient, setAmbient] = useState<{ src: string; id: number }[]>([]);
  const showAmbient = (src?: string) =>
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
      ? "/discovery?" +
        params({
          ...filters,
          score_min: scoreMin,
          score_max: scoreMax,
          votes_min: votesMin,
          limit: pageSize,
          page,
        })
      : "";
  const { result, retry } = useWallPage(query);
  const { data, error } = result;
  useEffect(() => {
    safeSessionSet("wall-v3-filter", JSON.stringify(filters));
    safeSessionSet("wall-v3-page", String(page));
  }, [filters, page]);
  useEffect(() => {
    if (!data?.items?.length) return;
    const position = safeSessionGet("wall-scroll");
    if (position) {
      window.scrollTo(0, Number(position));
      safeSessionRemove("wall-scroll");
    }
  }, [data]);
  useEffect(() => {
    if (!showFilters) return;
    const close = (event: KeyboardEvent) => {
      if (event.key === "Escape") setShowFilters(false);
    };
    addEventListener("keydown", close);
    return () => removeEventListener("keydown", close);
  }, [showFilters]);
  function update(change: Partial<Filters>) {
    setFilters((old) => ({ ...old, ...change }));
    setPage(1);
    safeSessionRemove("wall-scroll");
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
  if (filters.score_min || filters.score_max)
    narrowed.push([
      `评分 ${filters.score_min || "0"}–${filters.score_max || "10"}`,
      restore("score_min", "score_max"),
    ]);
  if (filters.votes_min)
    narrowed.push([`评分人数 ≥ ${filters.votes_min}`, restore("votes_min")]);
  const preview = !data?.items?.length && !!data?.preview_items?.length;
  const cards: Data[] = preview ? data!.preview_items : data?.items || [];
  const firstPoster = cards[0]?.poster;
  useEffect(() => {
    showAmbient(firstPoster);
  }, [firstPoster]);
  const waiting =
    !error && !cards.length && (!data || data.syncing || data.status === "syncing");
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
            type="button"
            className="wall-filter-toggle"
            aria-expanded={showFilters}
            aria-controls="wall-filters"
            onClick={() => setShowFilters(!showFilters)}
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
          <div className="posters wall-posters" ref={grid} aria-busy={waiting}>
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
                    <Cover src={subject.poster} alt={subject.title} />
                    <span className="format">
                      {types[subject.type] || subject.type}
                    </span>
                    {subject.plex_downloaded && (
                      <span
                        className="plex-check"
                        role="img"
                        aria-label={
                          subject.type === "Movie"
                            ? "Plex 已下载此电影"
                            : "Plex 已下载本季度 " + subject.plex_count + " 集"
                        }
                        title={
                          subject.type === "Movie"
                            ? "Plex 已有此电影"
                            : "Plex 已有本季度 " + subject.plex_count + " 集"
                        }
                      >
                        <Icon name="check" size={14} />
                        {subject.type === "Movie"
                          ? "已入库"
                          : "已入库 " + subject.plex_count + " 集"}
                      </span>
                    )}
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
                        {subject.votes > 0 && (
                          <span title="Bangumi 评分人数">
                            {Number(subject.votes).toLocaleString()} 人
                          </span>
                        )}
                      </div>
                      <div className="meta" title="首播日期">
                        {date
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
          {data?.status === "ready" && !cards.length && (
            <Empty>
              {filters.downloaded !== "all" && data.plex?.state !== "ready"
                ? (data.plex?.message || "正在读取 Plex 媒体库")
                : "当前筛选范围内没有作品。"}
              <button onClick={() => update(defaults)}>重置筛选</button>
            </Empty>
          )}
          {data?.complete && data.total_pages > 1 && (
            <Pagination
              count={data.total_pages}
              current={data.page}
              select={(n) => {
                setPage(n);
                window.scrollTo(0, 0);
              }}
            />
          )}
        </div>
        {showFilters && (
          <div className="wall-veil" onClick={() => setShowFilters(false)} />
        )}
        <aside
          id="wall-filters"
          className={"wall-filters" + (showFilters ? " is-open" : "")}
          aria-label="海报筛选"
        >
          <div className="wall-filters-head">
            <h2>筛选条件</h2>
            <button className="textbtn" onClick={() => update(defaults)}>
              重置筛选
            </button>
          </div>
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
            Plex 下载状态
            <select aria-label="Plex 下载状态" value={filters.downloaded}
              onChange={e => update({ downloaded: e.target.value })}>
              <option value="all">全部</option>
              <option value="yes" disabled={data?.plex?.state !== "ready"}>已下载</option>
              <option value="no" disabled={data?.plex?.state !== "ready"}>未下载</option>
            </select>
          </label>
          {data?.plex?.state === "unconfigured" && (
            <a className="plex-configure" href="#/settings?section=plex">连接 Plex 媒体服务器</a>
          )}
          {data?.plex && ["error", "syncing"].includes(data.plex.state) && (
            <div className="plex-filter-message" role="status">{data.plex.message}</div>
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
          {data?.updated_at && (
            <div className="footnote wall-updated">
              Bangumi 目录更新于{" "}
              {new Date(data.updated_at).toLocaleString("zh-CN", {
                hour12: false,
              })}
            </div>
          )}
          <button
            type="button"
            className="primary wall-filters-done"
            onClick={() => setShowFilters(false)}
          >
            查看结果
            {data?.complete && "（" + data.total + " 部）"}
          </button>
        </aside>
      </div>
    </section>
  );
}
