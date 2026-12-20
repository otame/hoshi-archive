import { useEffect, useEffectEvent } from "react";
import { flushSync } from "react-dom";
import { quarterMonths, quarterNow, quarters, yearNow } from "../lib/calendar";
import type { WallPage } from "../api/types";
import { prefetchPage } from "./useWallPage";
import type { Filters } from "./wallOptions";

// 按季浏览：现在看的是哪一季，前后怎么切，以及趁空预读相邻两季。
export function useWallSeason({
  filters,
  update,
  airing,
  query,
  data,
  seasonPath,
}: {
  filters: Filters;
  update: (change: Partial<Filters>) => void;
  airing: boolean;
  query: string;
  data?: WallPage;
  seasonPath: (f: Filters, n: number) => string;
}) {
  const months = filters.months.split(",").filter(Boolean).map(Number);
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
  const prefetchNeighbours = useEffectEvent(() => {
    for (const next of [quarter + 1, quarter - 1]) {
      if (next >= 0 && next < 4)
        prefetchPage(seasonPath({ ...filters, months: quarterMonths(next) }, 1));
    }
  });
  useEffect(() => {
    if (airing || quarter < 0 || !query || !pageReady) return;
    const timer = setTimeout(() => prefetchNeighbours(), 400);
    return () => clearTimeout(timer);
  }, [airing, quarter, query, pageReady]);
  return { months, quarter, step, unit, isNow };
}
