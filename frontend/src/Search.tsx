import React, { useEffect, useRef, useState } from "react";
import {
  Cover,
  Data,
  Empty,
  go,
  Icon,
  Notice,
  params,
  useLoad,
} from "./ui";

export function SearchBar({
  provider,
  search,
}: {
  provider: string;
  search: string;
}) {
  const initial = new URLSearchParams(search);
  const input = useRef<HTMLInputElement>(null);
  useEffect(() => {
    const focusSearch = (event: KeyboardEvent) => {
      if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "k") {
        event.preventDefault();
        input.current?.focus();
        input.current?.select();
      }
    };
    window.addEventListener("keydown", focusSearch);
    return () => window.removeEventListener("keydown", focusSearch);
  }, []);
  const given = initial.get("provider");
  const [q, Q] = useState(initial.get("q") || ""),
    [chosen, S] = useState(given === "tvdb" || given === "tmdb" ? given : "");
  const source = chosen || provider;
  return (
    <form
      role="search"
      aria-label="搜索作品"
      className="search-bar"
      onSubmit={(e) => {
        e.preventDefault();
        if (!q.trim()) return;
        go(
          "/wall?" +
            params({
              q: q.trim(),
              provider: source,
            }),
        );
      }}
    >
      <Icon name="search" />
      <input
        ref={input}
        type="search"
        aria-label="搜索作品"
        aria-keyshortcuts="Control+K Meta+K"
        required
        placeholder="搜索作品、别名或 ID"
        value={q}
        onChange={(e) => Q(e.target.value)}
      />
      <kbd aria-hidden="true">Ctrl K</kbd>
      <select
        aria-label="搜索来源"
        value={source}
        onChange={(e) => S(e.target.value)}
      >
        <option value="tmdb">TMDB</option>
        <option value="tvdb">TVDB</option>
      </select>
      <button type="submit" className="primary">
        搜索
      </button>
    </form>
  );
}

const kinds = [
  ["", "全部"],
  ["tv", "剧集"],
  ["movie", "电影"],
];

export function SearchResults({ search }: { search: string }) {
  const current: Data = Object.fromEntries(new URLSearchParams(search));
  const [page, P] = useState(1);
  const [year, Y] = useState<string>(current.year || "");
  const { data, error, loading } = useLoad("/works?" + search + "&page=" + page);
  const refine = (change: Data) =>
    go("/wall?" + params({ ...current, ...change }));
  const applyYear = (raw: string) => {
    const trimmed = raw.trim();
    if (!trimmed) {
      if (current.year) refine({ year: "" });
      return;
    }
    const n = Number(trimmed);
    if (Number.isInteger(n) && n >= 1900 && n <= 2100) {
      if (String(n) !== (current.year || "")) refine({ year: String(n) });
    }
  };
  const items: Data[] = data?.items || [];
  return (
    <section className="work-results" aria-label="搜索结果">
      <header className="results-head">
        <div>
          <h1>“{current.q}”的搜索结果</h1>
          <p className="muted">
            {loading ? "正在搜索…" : items.length > 0 && "选一部作品，下一步选季和片源"}
          </p>
        </div>
        <button className="quiet" onClick={() => go("/wall")}>
          <Icon name="close" size={16} />
          关闭结果
        </button>
      </header>
      <div className="results-refine">
        <div className="segments" role="group" aria-label="作品类型">
          {kinds.map(([value, label]) => (
            <button
              key={value}
              className={(current.kind || "") === value ? "chosen" : ""}
              aria-pressed={(current.kind || "") === value}
              onClick={() => refine({ kind: value })}
            >
              {label}
            </button>
          ))}
        </div>
        {/* 顶栏搜索框只留输入框，换数据源放在结果页上。 */}
        <div className="segments" role="group" aria-label="数据来源">
          {[
            ["tmdb", "TMDB"],
            ["tvdb", "TVDB"],
          ].map(([value, label]) => (
            <button
              key={value}
              className={current.provider === value ? "chosen" : ""}
              aria-pressed={current.provider === value}
              onClick={() => refine({ provider: value })}
            >
              {label}
            </button>
          ))}
        </div>
        <form
          onSubmit={(e) => {
            e.preventDefault();
            applyYear(year);
          }}
        >
          <label>
            首播年份
            <input
              type="number"
              min={1900}
              max={2100}
              step={1}
              placeholder="不限"
              value={year}
              onChange={(e) => Y(e.target.value)}
              onBlur={() => applyYear(year)}
            />
          </label>
        </form>
      </div>
      <Notice tone="error">{error}</Notice>
      {!loading && data && !items.length && (
        <Empty>没有找到对应作品，可改用原名或另一来源。</Empty>
      )}
      {!loading && (
        <div className="work-result-grid">
          {items.map((work) => (
            <button
              className="work-result-card"
              aria-label={[work.title, work.year, work.kind === "tv" ? "剧集" : "电影", "查看片源"].filter(Boolean).join(" · ")}
              key={work.kind + work.source_id}
              onClick={() =>
                go(
                  "/work/" +
                    [work.provider, work.kind, work.source_id].join("/") +
                    "?" +
                    params({ back: search }),
                )
              }
            >
              <span className="result-cover">
                <Cover src={work.poster} fallback={work.poster_fallback} alt="" />
              </span>
              <span className="result-copy">
                <strong title={work.title}>{work.title}</strong>
                <span className="result-meta">
                  {work.year || "年份未知"} ·{" "}
                  {work.kind === "tv" ? "剧集" : "电影"} ·{" "}
                  {work.provider.toUpperCase()}
                </span>
                {work.original_title && work.original_title !== work.title && (
                  <span className="result-original">{work.original_title}</span>
                )}
                {work.overview && (
                  <span className="result-overview">{work.overview}</span>
                )}
                <span className="result-open">
                  查看片源
                  <Icon name="right" size={14} />
                </span>
              </span>
            </button>
          ))}
        </div>
      )}
      <div className="pager">
        {page > 1 && <button onClick={() => P(page - 1)}>上一页</button>}
        {(data?.next_page ||
          data?.has_more ||
          page < (data?.total_pages || 0)) && (
          <button onClick={() => P(page + 1)}>下一页</button>
        )}
      </div>
    </section>
  );
}
