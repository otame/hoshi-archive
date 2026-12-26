import { useCallback, useEffect, useState } from "react";
import { useCatalogRefresh } from "./CatalogRefresh";
import { pollTimeout } from "../lib/polling";
import { api, Data } from "../api/client";
import { useLoad } from "../api/load";
import type { PlexStatus as PlexState } from "../api/types";
import { DRIVES } from "./settingsModel";

function useDrive(live: boolean, endpoint: string) {
  const [status, setStatus] = useState<{ data: Data | null; error: string; loading: boolean }>({
    data: null,
    error: "",
    loading: live,
  });
  const refresh = useCallback(async () => {
    if (!live) return;
    setStatus((old) => ({ ...old, loading: true }));
    try {
      const data = await api(endpoint);
      setStatus({ data, error: "", loading: false });
    } catch (e) {
      setStatus((old) => ({ ...old, error: (e as Error).message, loading: false }));
    }
  }, [live, endpoint]);
  useEffect(() => {
    void refresh();
  }, [refresh]);

  return { ...status, refresh };
}

/** 各模块的状态：侧栏异常标记和各分区共用，切换分区不重读。live 为 false（离线测试环境）时不读 OpenList。 */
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

  const openlist = useDrive(live, DRIVES.openlist.endpoint);
  const baidu = useDrive(live, DRIVES.baidu.endpoint);
  const drives = {
    openlist: {
      ...openlist,
      async refresh() {
        await openlist.refresh();
        if (baidu.data?.uses_115) await baidu.refresh();
      },
    },
    baidu,
  };

  return {
    plexLoad,
    plexRevision,
    setPlexTick,
    setPlexRevision,
    bangumiLoad,
    setBangumiTick,
    catalog,
    drives,
  };
}

export type ModuleStatusHook = ReturnType<typeof useModuleStatus>;
