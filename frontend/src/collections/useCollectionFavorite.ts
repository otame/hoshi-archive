import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { api } from "../api/client";
import { forgetKept, type useLoad } from "../api/load";
import type {
  CollectionDetail, CollectionFavorite, CollectionFavoriteState, CollectionList,
} from "../api/types";

type Page = CollectionList | CollectionDetail;
// 只保留还在途的写入。点完海报立即进入详情时，新页面也要等同一次提交。
const pending = new Map<string, Promise<CollectionFavoriteState>>();

function applyFavorite<T extends Page>(old: T, saved: CollectionFavoriteState): T {
  const update = <R extends { id: string }>(row: R) =>
    row.id === saved.id ? { ...row, favorited_at: saved.favorited_at } : row;
  if ("items" in old) return { ...old, items: old.items.map(update) };
  return {
    ...old,
    favorited_at: old.id === saved.id ? saved.favorited_at : old.favorited_at,
    siblings: (old.siblings || []).map(update),
  };
}

// 其他季的详情里也有这张片单的 siblings。保留当前页刚刚写好的缓存。
function forgetRelated(data: Page, id: string) {
  forgetKept("/tracking/dashboard");
  if ("items" in data) {
    const work = data.items.find((row) => row.id === id)?.work;
    for (const row of data.items) {
      if (row.id === id || (work && row.work.provider === work.provider &&
          row.work.kind === work.kind && String(row.work.source_id) === String(work.source_id))) {
        forgetKept("/collections/" + row.id);
      }
    }
    if (!work) forgetKept("/collections/" + id);
  } else {
    forgetKept("/collections");
    for (const row of data.siblings || []) {
      if (row.id !== data.id) forgetKept("/collections/" + row.id);
    }
  }
}

export function useCollectionFavorite<T extends Page>(
  { data, replace }: ReturnType<typeof useLoad<T>>,
  favoriteOnly = false,
) {
  const [error, setError] = useState("");
  const [undo, setUndo] = useState<{ id: string; title: string } | null>(null);
  const [busyIds, setBusyIds] = useState(() => new Set(pending.keys()));
  const inherited = useRef([...pending.values()]);
  // 轮询刷新时维持操作函数的引用，未变化的海报不必全部重画。
  const latest = useRef(data);
  useEffect(() => {
    latest.current = data;
    // 首次 GET 也可能晚于上一页的 PUT。拿到页面数据后再合并，避免用旧响应覆盖刚写入的值。
    if (!data) return;
    for (const write of inherited.current.splice(0)) {
      write.then((saved) => {
        if ("items" in data || data.id === saved.id || data.siblings?.some((s) => s.id === saved.id)) {
          replace((old) => applyFavorite(old, saved));
        }
      }, (e: Error) => setError(e.message)).finally(() => setBusyIds(new Set(pending.keys())));
    }
  }, [data, replace]);
  const setFavorite = useCallback(async (id: string, favorite: boolean, title: string) => {
    if (pending.has(id)) return;
    const payload: CollectionFavorite = { favorite };
    const write = api<CollectionFavoriteState>("/collections/" + id + "/favorite", "PUT", payload);
    pending.set(id, write);
    setBusyIds(new Set(pending.keys()));
    setError("");
    try {
      const saved = await write;
      replace((old) => applyFavorite(old, saved));
      if (latest.current) forgetRelated(latest.current, saved.id);
      if (favoriteOnly && !saved.favorited_at) setUndo({ id, title });
      else setUndo((old) => old?.id === id ? null : old);
    } catch (e) {
      setError((e as Error).message);
    } finally {
      pending.delete(id);
      setBusyIds(new Set(pending.keys()));
    }
  }, [replace, favoriteOnly]);
  const controls = useMemo(() => ({ busyIds, setFavorite }), [busyIds, setFavorite]);
  return { controls, error, undo };
}

export type FavoriteControls = ReturnType<typeof useCollectionFavorite>["controls"];
