import { useCallback, useState } from "react";
import { useAction } from "../api/load";
import type { CollectionBase } from "../api/types";
import { useBoostAvailability } from "./downloads";
import type { LibraryView } from "./filters";

/** 片库的多选：开没开、选了哪些片单、正在确认哪个操作，以及退出多选。 */
export function useLibrarySelection(items: CollectionBase[], view: LibraryView) {
  const [selecting, setSelecting] = useState(false);
  const [selected, setSelected] = useState<Set<string>>(() => new Set());
  const [confirming, setConfirming] = useState<"" | "cleanup" | "delete">("");
  const boost = useAction();
  const removal = useAction();
  const { connected, boostable } = useBoostAvailability(selecting || view === "list" ? items : []);
  // 哪张片单都能删除，所以都能选；正在逐个删除时先不让改选择。
  const blocked = removal.busy ? "正在删除选中的片单" : "";
  function stopSelecting() {
    setSelecting(false);
    setSelected(new Set());
    setConfirming("");
    boost.clear();
    removal.clear();
  }
  // useCallback：海报卡片靠它保持不变才能跳过重画。
  const toggle = useCallback((id: string) => {
    setConfirming("");
    setSelected((old) => {
      const next = new Set(old);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  }, []);
  // 海报墙上整部作品一起选。
  const toggleWork = useCallback((ids: string[], on: boolean) => {
    setConfirming("");
    setSelected((old) => {
      const next = new Set(old);
      for (const id of ids) {
        if (on) next.add(id);
        else next.delete(id);
      }
      return next;
    });
  }, []);
  return {
    selecting,
    setSelecting,
    selected,
    setSelected,
    confirming,
    setConfirming,
    boost,
    removal,
    connected,
    boostable,
    blocked,
    stopSelecting,
    toggle,
    toggleWork,
  };
}

export type LibrarySelection = ReturnType<typeof useLibrarySelection>;
