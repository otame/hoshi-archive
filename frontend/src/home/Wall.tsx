import { useEffect, useState } from "react";
import { Empty } from "../components/ui";
import { safeSessionGet, safeSessionRemove, safeSessionSet } from "../lib/session";
import type { WallPage } from "../api/types";
import "../components/poster.css";
import "./wall.css";
import { useWallSelection } from "./useWallSelection";
import { wallPaths } from "./wallPaths";
import { useWallPage } from "./useWallPage";
import { useWallFilterSheet } from "./useWallFilterSheet";
import { useWallSeason } from "./useWallSeason";
import { browserWeekday, narrowedFilters } from "./wallOptions";
import { useWallAmbient } from "./useWallAmbient";
import { WallMode, WallSeason, WallTools } from "./WallHeading";
import { WallNarrowed } from "./WallNarrowed";
import { WallNotice } from "./WallNotice";
import { WallPoster } from "./WallPoster";
import { Pagination } from "./WallPagination";
import { WallFilters } from "./WallFilters";

export function Wall() {
  const {
    filters,
    page,
    view,
    weekday,
    grid,
    columns,
    pageSize,
    setPage,
    update,
    switchView,
    pickWeekday,
    resetFilters,
  } = useWallSelection();
  const airing = view === "airing";
  const { filterWarning, query, pagePath, seasonPath } = wallPaths({
    filters,
    airing,
    weekday,
    page,
    pageSize,
  });
  const { result, retry } = useWallPage(query);
  const { data, error } = result;
  const [settled, setSettled] = useState<WallPage>();
  useEffect(() => {
    if (data && (data.items?.length || data.status === "ready")) setSettled(data);
  }, [data]);
  // 翻页、切星期、改筛选时，新的一页回来之前先留着上一屏（稍后变暗），不闪成骨架屏；
  // 骨架屏只在还没有任何内容可显示时出现。
  const syncingEmpty =
    data?.status === "syncing" && !data.items?.length && !data.preview_items?.length;
  const paging = Boolean(!error && query && settled?.items?.length && (!data || syncingEmpty));
  const activeData = paging ? settled : data;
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
  const {
    showFilters,
    setShowFilters,
    filterPanel,
    filterToggle,
    dragOffset,
    onSheetTouchStart,
    onSheetTouchMove,
    onSheetTouchEnd,
  } = useWallFilterSheet();
  const pickedTypes = filters.types.split(",");
  const { months, quarter, step, warmStep, unit, isNow } = useWallSeason({
    filters,
    update,
    airing,
    query,
    data,
    seasonPath,
  });
  const narrowed = narrowedFilters(filters, pickedTypes);
  const preview = !activeData?.items?.length && !!activeData?.preview_items?.length;
  const cards = preview
    ? activeData!.preview_items
    : activeData?.items || [];
  const firstPoster = cards[0]?.poster;
  const { ambient, showAmbient } = useWallAmbient(firstPoster);
  // 海报墙上方还有主视觉和多排片架，提前准备约一屏，省流模式仍按需加载。
  const connection = (navigator as Navigator & { connection?: { saveData?: boolean } }).connection;
  const warmCount = connection?.saveData ? 0 : Math.min(columns * 3, 18);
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
        <WallSeason
          airing={airing}
          weekday={weekday}
          todayWeekday={todayWeekday}
          pickWeekday={pickWeekday}
          unit={unit}
          step={step}
          warmStep={(delta) => warmStep(delta, warmCount > 0)}
          filters={filters}
          quarter={quarter}
          months={months}
          isNow={isNow}
          update={update}
        />
        <WallMode airing={airing} switchView={switchView} />
        <WallTools
          filters={filters}
          data={data}
          update={update}
          filterToggle={filterToggle}
          showFilters={showFilters}
          setShowFilters={setShowFilters}
          narrowed={narrowed}
        />
      </header>
      <div className="wall-layout">
        <div className="wall-catalog">
          {narrowed.length > 0 && (
            <WallNarrowed narrowed={narrowed} update={update} />
          )}
          <WallNotice
            filterWarning={filterWarning}
            error={error}
            data={data}
            preview={preview}
            setPage={setPage}
            retry={retry}
          />
          <div
            className={"posters wall-posters" + (paging ? " is-paging" : "")}
            ref={grid}
            aria-busy={waiting || paging}
          >
            {cards.map((subject, index) => (
              <WallPoster
                key={subject.subject_id}
                subject={subject}
                eager={index < warmCount}
                airing={airing}
                year={filters.year}
                showAmbient={showAmbient}
              />
            ))}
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
              grid={grid}
              pagePath={pagePath}
              warmCount={data?.status === "ready" && !data.syncing ? warmCount : 0}
            />
          )}
        </div>
        {showFilters && (
          <div className="wall-veil" onClick={() => setShowFilters(false)} />
        )}
        <WallFilters
          filterPanel={filterPanel}
          showFilters={showFilters}
          setShowFilters={setShowFilters}
          dragOffset={dragOffset}
          onSheetTouchStart={onSheetTouchStart}
          onSheetTouchMove={onSheetTouchMove}
          onSheetTouchEnd={onSheetTouchEnd}
          activeData={activeData}
          airing={airing}
          filters={filters}
          months={months}
          quarter={quarter}
          pickedTypes={pickedTypes}
          update={update}
          resetFilters={resetFilters}
        />
      </div>
    </section>
  );
}
