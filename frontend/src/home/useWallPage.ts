import { useEffect, useEffectEvent, useRef, useState } from "react";
import { api } from "../api/client";
import { pollTimeout } from "../lib/polling";
import type { SubjectFavorite, SubjectFavoriteState, WallPage } from "../api/types";

// 当季在播（AiringPage）比年度海报墙多几个字段，这里只读两者共有的部分。
type Load = { path: string; data?: WallPage; error?: string };

// Reopening a recently viewed, complete result should not need a network round trip.
// A page younger than FRESH_MS is shown as it is; an older one (up to KEEP_MS) is shown
// at once and quietly replaced when the server answers.
const FRESH_MS = 60_000;
const KEEP_MS = 10 * 60_000;
const pages = new Map<string, { data: WallPage; at: number }>();
const requests = new Map<string, { gen: number; promise: Promise<WallPage> }>();
const wallListeners = new Set<() => void>();
let cacheGen = 0;
// The Plex snapshot the cached pages were drawn from. A newer one changes their badges.
let plexSeen = 0;

function cachedPage(path: string) {
  const saved = pages.get(path);
  if (saved && saved.at + KEEP_MS < Date.now()) {
    pages.delete(path);
    return undefined;
  }
  return saved;
}

function keepPage(path: string, data: WallPage) {
  const stamp = Number(data.plex?.updated || 0);
  if (stamp && stamp !== plexSeen) {
    if (plexSeen) pages.clear();
    plexSeen = stamp;
  }
  // A Plex read in progress does not make the page wrong: it shows the last complete
  // snapshot, and the page is replaced once a newer one arrives (see above).
  if (data.status !== "ready" || data.syncing || data.plex?.state === "error") return;
  pages.delete(path);
  pages.set(path, { data, at: Date.now() });
  if (pages.size > 48) pages.delete(pages.keys().next().value!);
  return data;
}

// 邻季、翻页预读和正式打开共用请求。只用仍然有效的缓存结果预热图片。
export async function prefetchPage(path: string) {
  const saved = cachedPage(path);
  if (saved && saved.at + FRESH_MS > Date.now()) return saved.data;
  const gen = cacheGen;
  try {
    const data = await fetchPage(path, gen);
    if (gen !== cacheGen) return;
    return keepPage(path, data);
  } catch {
    // 预读失败不影响当前页，用户打开时照常请求。
  }
}

function clearWallCache(broadcast = false, saved?: SubjectFavoriteState) {
  cacheGen += 1;
  // 收藏不会改变未按收藏筛选的页码和排序，直接更新书签即可。筛选页需重读总数并补齐空位。
  if (saved) {
    for (const [path, page] of pages) {
      if (new URLSearchParams(path.split("?")[1]).get("favorite") !== "all") {
        pages.delete(path);
        continue;
      }
      const index = page.data.items.findIndex((card) => card.subject_id === saved.subject_id);
      if (index < 0) continue;
      const items = [...page.data.items];
      items[index] = { ...items[index], favorited_at: saved.favorited_at };
      page.data = { ...page.data, items };
    }
  } else pages.clear();
  requests.clear();
  if (broadcast) {
    try {
      localStorage.setItem("hoshi:wall-cache-gen", String(Date.now()));
    } catch {
      // 存储不可用时只是其他标签页收不到通知，本页缓存已经清空。
    }
  }
  wallListeners.forEach((fn) => fn());
}

window.addEventListener("plex-library-changed", () => clearWallCache(true));
window.addEventListener("hoshi:tracking-changed", () => clearWallCache(true));
window.addEventListener("hoshi:bangumi-changed", () => clearWallCache(true));
// 换了海报语言，记下的几页海报都不对了。
window.addEventListener("hoshi:settings-changed", () => clearWallCache(true));
window.addEventListener("storage", (event) => {
  if (event.key === "hoshi:wall-cache-gen") clearWallCache(false);
});

export function invalidateWallPages() {
  clearWallCache(true);
}

export async function setWallFavorite(id: number, favorite: boolean) {
  const body: SubjectFavorite = { favorite };
  const saved = await api<SubjectFavoriteState>(`/discovery/${id}/favorite`, "PUT", body);
  clearWallCache(true, saved);
}

function fetchPage(path: string, gen: number) {
  const pending = requests.get(path);
  if (pending && pending.gen === gen) return pending.promise;
  const entry = {
    gen,
    promise: api<WallPage>(path).finally(() => {
      if (requests.get(path)?.gen === gen) requests.delete(path);
    }),
  };
  requests.set(path, entry);
  return entry.promise;
}

export function useWallPage(path: string) {
  const [view, choose] = useState<Load>({ path: "" });
  const [attempt, retry] = useState(0);
  const [cacheEpoch, bumpEpoch] = useState(0);
  const forceNext = useRef(false);
  // 读取时判断是否需要强制刷新，响应本身不能触发下一次读取。
  const needsRefresh = useEffectEvent(() =>
    view.path === path && !!(view.error || view.data?.status === "error" || view.data?.status === "stale"),
  );
  useEffect(() => {
    const onInvalidate = () => bumpEpoch((n) => n + 1);
    wallListeners.add(onInvalidate);
    return () => {
      wallListeners.delete(onInvalidate);
    };
  }, []);
  useEffect(() => {
    if (!path) return;
    let alive = true;
    let stop = () => {};
    const forced = forceNext.current;
    forceNext.current = false;
    const saved = forced ? undefined : cachedPage(path);
    if (saved) {
      choose({ path, data: saved.data });
      if (
        saved.at + FRESH_MS > Date.now() &&
        !saved.data.plex?.syncing &&
        !saved.data.posters_pending
      )
        return;
    }
    async function read(force = false) {
      const gen = cacheGen;
      try {
        const data = await fetchPage(path + (force ? "&refresh=true" : ""), gen);
        if (gen !== cacheGen) {
          if (alive) read(false);
          return;
        }
        keepPage(path, data);
        if (!alive) return;
        choose({ path, data });
        if (data.syncing || data.status === "syncing" || data.plex?.syncing)
          stop = pollTimeout(read, data.plex?.syncing && !data.syncing ? 1500 : 600);
        // 有海报还在后台按海报语言查：过一会儿再取，查到的就换上。
        else if (data.posters_pending) stop = pollTimeout(read, 2000);
      } catch (error) {
        // Already showing a cached page: keep it rather than replacing it with an error.
        if (alive && gen === cacheGen && !saved)
          choose({ path, error: (error as Error).message });
      }
    }
    read(forced || (attempt > 0 && needsRefresh()));
    return () => {
      alive = false;
      stop();
    };
  }, [path, attempt, cacheEpoch]);
  return {
    result: view.path === path ? view : { path, data: cachedPage(path)?.data },
    retry: () => {
      cacheGen += 1;
      pages.clear();
      requests.clear();
      forceNext.current = true;
      retry((n) => n + 1);
    },
  };
}
