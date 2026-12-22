import { useEffect, useRef, useState, type RefObject } from "react";
import type { WallCard } from "../api/types";
import { preloadWhenIdle } from "../lib/lazy";
import { prefetchPage } from "./useWallPage";

export function warmPoster(card: WallCard) {
  const src = card.poster || card.poster_fallback;
  if (!src) return;
  const image = new Image();
  image.fetchPriority = "low";
  image.src = src;
}

// 靠近页码才预读下一页。鼠标或键盘停在别的页码上时，改为预读那一页。
export function useWallPrefetch(
  grid: RefObject<HTMLDivElement | null>,
  path: string,
  warmCount: number,
) {
  const nav = useRef<HTMLElement>(null);
  const [near, setNear] = useState(false);
  useEffect(() => {
    const observer = new IntersectionObserver(
      ([entry]) => setNear(entry.isIntersecting),
      { rootMargin: "320px 0px" },
    );
    observer.observe(nav.current!);
    return () => observer.disconnect();
  }, []);

  useEffect(() => {
    if (!near || !path || !warmCount) return;
    let stopped = false;
    let rows: IntersectionObserver | undefined;
    async function warm() {
      const page = await prefetchPage(path);
      if (stopped || document.hidden || !page?.complete || !grid.current || !nav.current) return;
      // 窄屏页码在末尾，短页也会滚到新的页尾。
      if (getComputedStyle(nav.current).position !== "sticky") {
        page.items.slice(-warmCount).forEach(warmPoster);
        return;
      }
      // 桌面页码吸附在视口底部，翻页不改变滚动位置。只预读眼前格子对应的图。
      const slots = Array.from(grid.current.children).slice(0, page.items.length);
      rows = new IntersectionObserver(
        (entries, observer) => {
          for (const entry of entries) {
            if (!entry.isIntersecting || stopped || document.hidden) continue;
            observer.unobserve(entry.target);
            warmPoster(page.items[slots.indexOf(entry.target)]);
          }
        },
        { rootMargin: "160px 0px" },
      );
      for (const slot of slots) rows.observe(slot);
    }
    let cancel = () => {};
    const timer = window.setTimeout(() => {
      cancel = preloadWhenIdle([warm]);
    }, 120);
    return () => {
      stopped = true;
      clearTimeout(timer);
      cancel();
      rows?.disconnect();
    };
  }, [grid, near, path, warmCount]);
  return nav;
}
