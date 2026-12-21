import React from "react";
import { quarterMonths, quarterNow, quarters, yearNow } from "../lib/calendar";
import { Icon } from "../components/icons";
import type { WallPage } from "../api/types";
import { regions, sorts, weekdays, type Filters, type View } from "./wallOptions";

// 海报墙页头的三块：标题与换季（当季在播时换成放送星期）、两种视图的切换、工具栏（部数、排序、筛选开关）。

export function WallSeason({
  airing,
  weekday,
  todayWeekday,
  pickWeekday,
  unit,
  step,
  warmStep,
  filters,
  quarter,
  months,
  isNow,
  update,
}: {
  airing: boolean;
  weekday: number;
  todayWeekday: number;
  pickWeekday: (next: number) => void;
  unit: string;
  step: (delta: number) => void;
  warmStep: (delta: number) => void;
  filters: Filters;
  quarter: number;
  months: number[];
  isNow: boolean;
  update: (change: Partial<Filters>) => void;
}) {
  return (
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
          onPointerEnter={() => warmStep(-1)}
          onFocus={() => warmStep(-1)}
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
          onPointerEnter={() => warmStep(1)}
          onFocus={() => warmStep(1)}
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
  );
}

export function WallMode({
  airing,
  switchView,
}: {
  airing: boolean;
  switchView: (next: View) => void;
}) {
  return (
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
  );
}

export function WallTools({
  filters,
  data,
  update,
  filterToggle,
  showFilters,
  setShowFilters,
  narrowed,
}: {
  filters: Filters;
  data?: WallPage;
  update: (change: Partial<Filters>) => void;
  filterToggle: React.RefObject<HTMLButtonElement | null>;
  showFilters: boolean;
  setShowFilters: React.Dispatch<React.SetStateAction<boolean>>;
  narrowed: [string, Partial<Filters>][];
}) {
  return (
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
  );
}
