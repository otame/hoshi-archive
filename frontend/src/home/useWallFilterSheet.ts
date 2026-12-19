import React, { useEffect, useRef, useState } from "react";

// 筛选面板的开合：按 Esc 或点到面板外面收起；窄屏上它是底部抽屉，还可以按住往下拖着收起。
export function useWallFilterSheet() {
  const [showFilters, setShowFilters] = useState(false);
  const filterPanel = useRef<HTMLElement>(null);
  const filterToggle = useRef<HTMLButtonElement>(null);
  const sheetDrag = useRef<{
    y: number;
    time: number;
    active: boolean;
  } | null>(null);
  const [dragOffset, setDragOffset] = useState(0);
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
  return {
    showFilters,
    setShowFilters,
    filterPanel,
    filterToggle,
    dragOffset,
    onSheetTouchStart,
    onSheetTouchMove,
    onSheetTouchEnd,
  };
}
