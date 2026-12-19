import { useCallback, useState } from "react";
import { useAction } from "../api/load";
import type { CollectionBase } from "../api/types";
import { hasSources, useBoostAvailability } from "./downloads";
import type { LibraryView } from "./filters";

/** 片库的多选：开没开、选了哪些片单、哪些片单能选，以及退出多选。 */
export function useLibrarySelection(items: CollectionBase[], view: LibraryView) {
  const [selecting, setSelecting] = useState(false);
  const [selected, setSelected] = useState<Set<string>>(() => new Set());
  const [confirmBatch, setConfirmBatch] = useState(false);
  const boost = useAction();
  const { connected, boostable } = useBoostAvailability(selecting || view === "list" ? items : []);
  // 多选后可以清理源文件，也可以交给 115 加速；两样都做不了的片单选不了。
  const pickable = useCallback((c: CollectionBase) => hasSources(c) || boostable(c), [boostable]);
  const blocked = connected
    ? "没有待清理的源文件，也没有可 115 加速的任务"
    : "没有已下载完成、待清理的任务";
  function stopSelecting() {
    setSelecting(false);
    setSelected(new Set());
    setConfirmBatch(false);
    boost.clear();
  }
  // useCallback：海报卡片靠它保持不变才能跳过重画。
  const toggle = useCallback((id: string) => {
    setConfirmBatch(false);
    setSelected((old) => {
      const next = new Set(old);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  }, []);
  // 海报墙上整部作品一起选。
  const toggleWork = useCallback((ids: string[], on: boolean) => {
    setConfirmBatch(false);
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
    confirmBatch,
    setConfirmBatch,
    boost,
    connected,
    boostable,
    pickable,
    blocked,
    stopSelecting,
    toggle,
    toggleWork,
  };
}

export type LibrarySelection = ReturnType<typeof useLibrarySelection>;
