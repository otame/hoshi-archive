import { useState } from "react";
import { useLoad } from "../api/load";
import type { ActivityPage, ActivityQuery } from "../api/types";
import { usePollTick } from "../lib/polling";

export function useActivityPage({ scope, category, collection_id }: ActivityQuery) {
  const [cursors, setCursors] = useState<number[]>([]);
  const [tick, setTick] = useState(0);
  const before = cursors.at(-1);
  const poll = usePollTick(5000, { enabled: !before });
  const params = new URLSearchParams();
  if (scope) params.set("scope", scope);
  if (category) params.set("category", category);
  if (collection_id) params.set("collection_id", collection_id);
  if (before) params.set("before", String(before));
  const { data, loading, error } = useLoad<ActivityPage>("/activity?" + params, tick + poll);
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
