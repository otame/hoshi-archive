import { useMemo, useRef } from "react";
import type { SourceTier } from "../lib/source";
import { scopePending, watchText } from "../components/readiness";
import type { CollectionBase } from "../api/types";
import { scopeOf } from "./scope";
import { isSettled, settledFault, sourceTierOf, statusTone } from "./status";

// 轮询每次都拿到一批新对象。内容没变的片单沿用上次的对象，海报卡片（React.memo）就不用重画。
export function useSameItems<T extends { id: string }>(items: T[]): T[] {
  const seen = useRef(new Map<string, { text: string; item: T }>());
  return useMemo(() => {
    const next = new Map<string, { text: string; item: T }>();
    const same = items.map((item) => {
      const text = JSON.stringify(item);
      const old = seen.current.get(item.id);
      const kept = old && old.text === text ? old : { text, item };
      next.set(item.id, kept);
      return kept.item;
    });
    seen.current = next;
    return same;
  }, [items]);
}

function workKey(c: CollectionBase): string {
  const w = c.work;
  return w.source_id ? [w.provider, w.kind, w.source_id].join(":") : "collection:" + c.id;
}

export function countWorks(items: CollectionBase[]): number {
  return new Set(items.map(workKey)).size;
}

export type WorkGroup = { key: string; members: CollectionBase[] };

// 正片季在前，只有特别篇的排最后；同一季里先播的在前，再按建片单的先后。
function bySeason(a: CollectionBase, b: CollectionBase): number {
  const place = (c: CollectionBase): [number, number] => {
    const scope = scopeOf(c);
    return [scope.seasons.find((s) => s > 0) ?? Infinity, scope.first ?? 0];
  };
  const [x, y] = [place(a), place(b)];
  return x[0] - y[0] || x[1] - y[1] || a.created.localeCompare(b.created);
}

// 把片单按作品归组，组的先后照片单原来的顺序（最新的那张在哪，这部作品就排在哪）。
// 成员没变的组沿用上次的对象，海报卡片（React.memo）就不用重画。
export function useWorkGroups(items: CollectionBase[]): WorkGroup[] {
  const seen = useRef(new Map<string, WorkGroup>());
  return useMemo(() => {
    const found = new Map<string, CollectionBase[]>();
    for (const c of items) {
      const key = workKey(c);
      const members = found.get(key);
      if (members) members.push(c);
      else found.set(key, [c]);
    }
    const next = new Map<string, WorkGroup>();
    const groups: WorkGroup[] = [];
    for (const [key, members] of found) {
      if (members.length > 1) members.sort(bySeason);
      const old = seen.current.get(key);
      const kept =
        old &&
        old.members.length === members.length &&
        old.members.every((m, i) => m === members[i])
          ? old
          : { key, members };
      next.set(key, kept);
      groups.push(kept);
    }
    seen.current = next;
    return groups;
  }, [items]);
}

// 一张海报只说一句状态，说的是这部作品里最该留意的那张片单：等人处理的先说，其次是还在路上的；
// 都就绪了就是挂着事的那张，再没有就是第一季。点海报进的也是这一张。
export function leadOf(members: CollectionBase[]): CollectionBase {
  const open = members.filter((c) => !isSettled(c));
  return (
    open.find(scopePending) ||
    open.find((c) => statusTone(c) === "warn") ||
    open.find((c) => statusTone(c) === "info") ||
    open[0] ||
    members.find((c) => settledFault(c)) ||
    members[0]
  );
}

export function tierOf(members: CollectionBase[]): SourceTier | null {
  const tiers = new Set(members.map(sourceTierOf).filter((t) => t !== null));
  const known = [...tiers].filter((t) => t !== "unknown");
  if (!known.length) return tiers.size ? "unknown" : null;
  return known.length === 1 ? known[0] : "mixed";
}

// 几季合在一起看到哪了：都看完、都没看照直说，否则说一共看了多少集。
// text 给读屏念，可以带下一集；chip 是海报右下角那枚小标，和首页一样只说「已看完」「已看 N 集」，
// 一集都没看完的不贴。
export function watchOf(
  members: CollectionBase[],
): { text: string; state: string; chip: string } | null {
  const movie = members[0].work.kind === "movie";
  const chipOf = (state: string, watched: number) =>
    state === "watched" ? "已看完" : watched > 0 && !movie ? `已看 ${watched} 集` : "";
  if (members.length === 1) {
    const r = members[0].readiness;
    const text = watchText(r, movie);
    const state = r?.watch?.state || "";
    return text ? { text, state, chip: chipOf(state, r?.watch?.watched || 0) } : null;
  }
  const seen = members.flatMap((c) => (c.readiness?.watch ? [c.readiness.watch] : []));
  if (!seen.length) return null;
  if (seen.length === members.length && seen.every((w) => w.state === "watched")) {
    return { text: "已看完", state: "watched", chip: "已看完" };
  }
  if (seen.every((w) => w.state === "unwatched")) {
    return { text: "还没看", state: "unwatched", chip: "" };
  }
  const watched = seen.reduce((sum, w) => sum + (w.watched || 0), 0);
  return { text: `已看 ${watched} 集`, state: "watching", chip: chipOf("watching", watched) };
}
