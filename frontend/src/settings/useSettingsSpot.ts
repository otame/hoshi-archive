// 设置页当前在哪：地址里的分区与卡片、整理命名两栏的展开，以及跳到某个字段的定位。
import { useEffect, useRef, useState } from "react";
import type { NamingKind } from "./NamingSettings";
import { go } from "../lib/navigation";
import { ErrorSpot, resolveSpot, settingsRoute } from "./settingsModel";

/** 按字段名找到要聚焦的输入框；列表字段先找第 index 行。 */
function findField(field: string, index?: number): HTMLElement | null {
  const direct =
    (index !== undefined && document.getElementById(`setting-${field}-${index}`)) ||
    document.getElementById("setting-" + field);
  if (direct) return direct;
  const box = document.querySelector<HTMLElement>(`[data-field="${CSS.escape(field)}"]`);
  return (
    box?.querySelector<HTMLElement>("input:not([disabled]), select:not([disabled]), textarea") ?? box
  );
}

export function useSettingsSpot(search: string) {
  // 地址是唯一的来源：#/settings?section=<分区>&panel=<卡片>，换分区只改地址，表单不卸载。
  const query = new URLSearchParams(search);
  const { section, panel } = resolveSpot(query.get("section"), query.get("panel"));
  const [naming, setNaming] = useState<Record<NamingKind, boolean>>(() => {
    const open = section === "library" && panel === "naming";
    return { tv: open, movie: open };
  });
  const [seenSearch, setSeenSearch] = useState(search);
  if (seenSearch !== search) {
    setSeenSearch(search);
    if (section === "library" && panel === "naming") setNaming({ tv: true, movie: true });
  }

  // ---- 定位：切到分区、展开折叠的卡片、滚动并聚焦到出错的输入框。
  const focusTarget = useRef<{ field?: string; index?: number } | null>(null);
  const [revealTick, setRevealTick] = useState(0);
  function reveal(spot: ErrorSpot) {
    if (spot.section === "library" && spot.panel === "naming") {
      const f = spot.field ?? "";
      setNaming((open) => ({
        tv: open.tv || !f.startsWith("movie_"),
        movie: open.movie || !f.startsWith("tv_"),
      }));
    }
    focusTarget.current = { field: spot.field, index: spot.index };
    const route = settingsRoute(spot.section, spot.panel);
    if (route !== "/settings?" + search) go(route);
    else setRevealTick((n) => n + 1);
  }
  useEffect(() => {
    const target = focusTarget.current;
    focusTarget.current = null;
    if (!panel && !target?.field) return;
    // 等新分区（或刚展开的命名区）画出来再滚动。
    const frame = requestAnimationFrame(() => {
      const input = target?.field ? findField(target.field, target.index) : null;
      const box = input ?? (panel ? document.getElementById("settings-panel-" + panel) : null);
      if (!box) return;
      box.scrollIntoView({ behavior: "smooth", block: input ? "center" : "start" });
      input?.focus({ preventScroll: true });
    });
    return () => cancelAnimationFrame(frame);
  }, [search, panel, revealTick]);

  return { section, panel, naming, setNaming, reveal };
}
