import React from "react";
import { quarterMonths, quarters, yearNow } from "../lib/calendar";
import { Icon } from "../components/icons";
import type { WallPage } from "../api/types";
import { bangumiFilters, regions, sourceTiers, types, type Filters } from "./wallOptions";

// 筛选面板：宽屏在海报右侧，窄屏是从底部升起的抽屉。开合与拖动的状态在 useWallFilterSheet 里。
export function WallFilters({
  filterPanel,
  showFilters,
  setShowFilters,
  dragOffset,
  onSheetTouchStart,
  onSheetTouchMove,
  onSheetTouchEnd,
  activeData,
  airing,
  filters,
  months,
  quarter,
  pickedTypes,
  update,
  resetFilters,
}: {
  filterPanel: React.RefObject<HTMLElement | null>;
  showFilters: boolean;
  setShowFilters: (open: boolean) => void;
  dragOffset: number;
  onSheetTouchStart: (event: React.TouchEvent<HTMLElement>) => void;
  onSheetTouchMove: (event: React.TouchEvent<HTMLElement>) => void;
  onSheetTouchEnd: () => void;
  activeData?: WallPage;
  airing: boolean;
  filters: Filters;
  months: number[];
  quarter: number;
  pickedTypes: string[];
  update: (change: Partial<Filters>) => void;
  resetFilters: () => void;
}) {
  return (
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
      <label className="wall-field">
        本地收藏
        <select
          aria-label="本地收藏"
          value={filters.favorite}
          onChange={(e) => update({ favorite: e.target.value })}
        >
          <option value="all">全部</option>
          <option value="yes">已收藏</option>
          <option value="no">未收藏</option>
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
  );
}
