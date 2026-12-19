import { useCallback, useEffect, useState } from "react";
import { useCatalogRefresh } from "./CatalogRefresh";
import { pollTimeout } from "../lib/polling";
import { api, Data } from "../api/client";
import { useLoad } from "../api/load";
import type { PlexStatus as PlexState } from "../api/types";

/** 各模块的状态：侧栏异常标记和各分区共用，切换分区不重读。live 为 false（演示模式）时不读 OpenList。 */
export function useModuleStatus(live: boolean) {
  const [plexTick, setPlexTick] = useState(0);
  const [plexRevision, setPlexRevision] = useState(0);
  const plexLoad = useLoad<PlexState>("/plex/status", plexTick);
  useEffect(() => {
    if (!plexLoad.data?.syncing) return;
    return pollTimeout(() => setPlexTick((n) => n + 1), 1200);
  }, [plexLoad.data]);

  const [bangumiTick, setBangumiTick] = useState(0);
  const bangumiLoad = useLoad("/bangumi/status", bangumiTick);
  useEffect(() => {
    if (!bangumiLoad.data?.syncing) return;
    return pollTimeout(() => setBangumiTick((n) => n + 1), 1500);
  }, [bangumiLoad.data]);
  // 后台同步完成后收藏数会变，海报墙也要跟着重新标。
  const synced = bangumiLoad.data?.synced || 0;
  useEffect(() => {
    if (synced) window.dispatchEvent(new Event("hoshi:bangumi-changed"));
  }, [synced]);

  const catalog = useCatalogRefresh();

  const [openlist, setOpenlist] = useState<{ data: Data | null; error: string; loading: boolean }>({
    data: null,
    error: "",
    loading: live,
  });
  const loadOpenlist = useCallback(async () => {
    if (!live) return;
    setOpenlist((old) => ({ ...old, loading: true }));
    try {
      const data = await api("/openlist");
      setOpenlist({ data, error: "", loading: false });
    } catch (e) {
      setOpenlist((old) => ({ ...old, error: (e as Error).message, loading: false }));
    }
  }, [live]);
  useEffect(() => {
    void loadOpenlist();
  }, [loadOpenlist]);

  return {
    plexLoad,
    plexRevision,
    setPlexTick,
    setPlexRevision,
    bangumiLoad,
    setBangumiTick,
    catalog,
    openlist,
    loadOpenlist,
  };
}

export type ModuleStatusHook = ReturnType<typeof useModuleStatus>;
