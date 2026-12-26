import { useState } from "react";
import { useLoad } from "../api/load";
import type { ActivityPage, ActivityQuery } from "../api/types";
import { usePolling } from "../lib/polling";

export function useActivityPage({ scope, category, collection_id }: ActivityQuery) {
  const [cursors, setCursors] = useState<number[]>([]);
  const [tick, setTick] = useState(0);
  const before = cursors.at(-1);
  const params = new URLSearchParams();
  if (scope) params.set("scope", scope);
  if (category) params.set("category", category);
  if (collection_id) params.set("collection_id", collection_id);
  if (before) params.set("before", String(before));
  const { data, loading, error, refresh: reread } = useLoad<ActivityPage>("/activity?" + params, tick);
  // 日志自己看不出「还有事在走」：刚有新记录、刚做过操作的那一阵照 5 秒读（usePolling 的通用规则），
  // 安静下来就放慢。翻到更早的记录时不刷新。
  usePolling(reread, { fastMs: 5000, active: !!error, enabled: !before });
  const next = data?.next_before;
  return {
    data,
    error,
    before,
    refresh() {
      setCursors([]);
      setTick((n) => n + 1);
    },
    pager: {
      loading,
      newer: before ? () => setCursors((v) => v.slice(0, -1)) : undefined,
      older: next ? () => setCursors((v) => [...v, next]) : undefined,
    },
  };
}

export function ActivityPager({ loading, newer, older }: ReturnType<typeof useActivityPage>["pager"]) {
  if (!newer && !older) return null;
  return (
    <div className="pager">
      {newer && <button disabled={loading} onClick={newer}>较新记录</button>}
      {older && <button disabled={loading} onClick={older}>更早记录</button>}
    </div>
  );
}
