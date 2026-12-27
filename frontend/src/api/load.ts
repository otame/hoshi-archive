import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { api, ApiError, type Data } from "./client";
import { keepCache } from "./cache";
import { dataMoved } from "../lib/polling";

// 详情页读到的数据留在内存里：再次打开同一部作品先画出上次的结果，同时在后台刷新；
// 条目页认出作品时也借它预取作品页的数据，跳过去时请求已经在路上。
const KEEP_MS = 10 * 60_000;
// 收藏、确认对照、改片源之后，留着的旧结果都不再可信。
const kept = keepCache<unknown>({
  max: 60,
  staleOn: ["hoshi:tracking-changed", "hoshi:login-required", "hoshi:signed-out"],
});
// 导航预取完成后或还在路上时发生了写操作，进入页面时就得重新问。
addEventListener("hoshi:written", () => kept.dropPrefetched());

/** 读一个 GET 接口并把结果留在内存里；同一路径正在读时接上那次请求，fresh 时重新问。
 *  T 是响应类型（见 api/types.ts），没给时退回宽松的 Data。 */
export function keptGet<T = Data>(path: string, fresh = false, reuseMs = 0): Promise<T> {
  // 服务端答了「不行」（比如片单已经删掉），上次的结果就不可信了；只是没连上的话先留着。
  return kept.ask(path, { fresh, reuseMs, gone: (error) => error instanceof ApiError }) as Promise<T>;
}

export function prefetch(path: string, reuseMs = 0) {
  keptGet(path, false, reuseMs).catch(() => {});
}

/** 这个路径上的东西已经删掉了：留着的旧结果不要再画出来。 */
export function forgetKept(path: string) {
  kept.drop(path);
}

function peekKept<T>(path: string, keep: boolean): { data: T | null; at: number } {
  const entry = keep && path ? kept.peek(path, KEEP_MS) : undefined;
  return entry?.data ? { data: entry.data as T, at: entry.at } : { data: null, at: 0 };
}

/** 两份接口数据（JSON）内容是否一样。 */
function same(a: unknown, b: unknown): boolean {
  if (a === b) return true;
  if (!a || !b || typeof a !== "object" || typeof b !== "object") return false;
  if (Array.isArray(a) !== Array.isArray(b)) return false;
  if (Array.isArray(a)) {
    const other = b as unknown[];
    return a.length === other.length && a.every((item, i) => same(item, other[i]));
  }
  const left = a as Record<string, unknown>;
  const right = b as Record<string, unknown>;
  const keys = Object.keys(left);
  return (
    keys.length === Object.keys(right).length &&
    keys.every((key) => Object.hasOwn(right, key) && same(left[key], right[key]))
  );
}

/** useLoad 的读取时钟：读取什么时候发出、什么时候回来。单独订阅，不经过 React 状态——
 *  内容没变的刷新也会让它前进，但不带着页面重画。 */
export interface ReadClock {
  /** 手上这份数据最近一次读到的时刻（毫秒），还没有数据时为 0。服务端答「没有变化」（304）也算读到了，
   *  所以要判断读取是否迟到看它，不要看响应体里的时间。 */
  at(): number;
  /** 从哪一刻起一直在等新的结果：上次读到以后，第一次还没回来（或失败了）的读取发出的时刻；没有在等时为 0。 */
  waiting(): number;
  /** 读取发出、回来时调 fn；返回取消订阅的函数。 */
  subscribe(fn: () => void): () => void;
}

type View<T> = { data: T | null; error: string; loading: boolean };

/** 读取并在 tick 变化时刷新一个 GET 接口。T 是响应类型（见 api/types.ts），
 *  没给时退回宽松的 Data。
 *  `keep`：先用内存里上次的结果画出来，再在后台刷新（见 keptGet）。
 *  `loading`：页面在等的读取还没回来——第一次读、换了地址、tick 变了。
 *  `refresh()`：后台再读一遍，给定时刷新用（lib/polling.ts 的 usePolling）。它不动 loading；
 *  读回来的内容和手上的一样（或服务端答 304）时什么都不更新，data 还是原来那个对象，页面不重画。
 *  tick 触发的读取和以前一样：loading 亮起再放下，data 换成新读到的对象。
 *  `clock`：读取时钟，见 ReadClock。 */
export function useLoad<T = Data>(path: string, tick = 0, keep = false) {
  const [result, setResult] = useState<View<T>>(() => ({
    data: peekKept<T>(path, keep).data,
    error: "",
    loading: true,
  }));
  // A poll must never discard the answer it is still waiting for, or a server that is
  // slower than the polling interval would leave the page empty forever.
  const job = useRef<{
    path: string;
    again: boolean;
    controller: AbortController | null;
    data: T | null;
    at: number;
    waiting: number;
    /** 页面在等的读取还没回来；后台刷新不算。 */
    asked: boolean;
    /** 最近一次交给 React 的结果：和它一样就不再 setState。 */
    shown: View<T>;
    watchers: Set<() => void>;
  }>({
    path: "",
    again: false,
    controller: null,
    data: result.data,
    at: 0,
    waiting: 0,
    asked: false,
    shown: result,
    watchers: new Set(),
  });
  const show = useCallback((next: View<T>) => {
    const current = job.current;
    const old = current.shown;
    if (old.data !== next.data || old.error !== next.error || old.loading !== next.loading) {
      current.shown = next;
      setResult(next);
    }
    current.watchers.forEach((fn) => fn());
  }, []);
  useEffect(() => {
    const current = job.current;
    return () => {
      current.controller?.abort();
      current.controller = null;
      current.path = "";
    };
  }, []);
  // asked：页面要的读取（要亮出 loading）；否则是后台刷新，只刷已经在读的这个地址。
  const load = useCallback(
    (asked: boolean) => {
      const current = job.current;
      const refreshing = !!path && current.path === path;
      if (!asked && !refreshing) return;
      if (refreshing && current.controller) {
        current.again = true;
        if (asked) {
          current.asked = true;
          show({ ...current.shown, loading: true });
        }
        return;
      }
      current.controller?.abort();
      current.controller = null;
      current.path = path;
      if (!refreshing) Object.assign(current, peekKept<T>(path, keep), { waiting: 0 });
      if (!path) {
        current.asked = false;
        show({ data: null, error: "", loading: false });
        return;
      }
      if (asked) {
        current.asked = true;
        show(
          refreshing
            ? { ...current.shown, loading: true }
            : { data: current.data, error: "", loading: true },
        );
      }
      let loaded = false;
      const done = (error: string) => {
        // 等它回来还要再读一遍时，loading 留到那一遍回来再放下。
        if (!current.again) current.asked = false;
        show({ data: current.data, error, loading: current.asked });
      };
      const read = () => {
        const controller = new AbortController();
        current.controller = controller;
        current.again = false;
        current.waiting ||= Date.now();
        current.watchers.forEach((fn) => fn());
        const mine = () => current.controller === controller;
        // 第一次读可以接上已经在路上的预取；刷新必须重新问一遍。
        (keep
          ? keptGet<T>(path, refreshing || loaded)
          : api<T>(path, "GET", undefined, controller.signal)
        )
          .then((data) => {
            if (!mine()) return;
            // 后台刷新读回来的内容没变（服务端答 304，或者和手上的一样）就沿用手上的对象：
            // 页面和按对象记着结果的地方都不用重算。页面要的读取照旧交出新读到的那一份——
            // 有的地方靠「又读到了一次」安排下一步（如 useModuleStatus 的同步进度）。
            // 内容变了的话告诉定时刷新，接下来盯紧一点。
            const had = current.data;
            const changed = had === null || !same(had, data);
            if (changed || current.asked) current.data = data;
            if (changed && had !== null) dataMoved();
            current.at = Date.now();
            current.waiting = 0;
            done("");
          })
          .catch((e) => {
            if (!mine()) return;
            // Keep what is on screen when a refresh fails: forms and search results in
            // the page would otherwise be lost to a single dropped request.
            // 先画出来的旧结果（keep）只在没连上时留着：服务端答了「没有」，就不该再摆着它。
            const stays = refreshing || loaded || (keep && !(e instanceof ApiError));
            if (!stays) Object.assign(current, { data: null, at: 0 });
            done(e.message);
          })
          .finally(() => {
            if (!mine()) return;
            loaded = true;
            current.controller = null;
            if (current.again) read();
          });
      };
      read();
    },
    [path, keep, show],
  );
  useEffect(() => load(true), [load, tick]);
  const refresh = useCallback(() => load(false), [load]);
  // 写入可能只返回一行。以最近一次读写为准，连续写回时不用等待 React 重新渲染。
  const replace = useCallback((next: T | ((old: T) => T)) => {
    const current = job.current;
    if (current.path !== path) {
      if (keep) forgetKept(path);
      return;
    }
    let data: T;
    if (typeof next === "function") {
      if (current.data === null) return;
      data = (next as (old: T) => T)(current.data);
    } else data = next;
    current.controller?.abort();
    current.controller = null;
    current.again = false;
    current.asked = false;
    current.data = data;
    current.at = Date.now();
    current.waiting = 0;
    // 同时移除 pending，写入前的 keptGet 即使晚到也不能把旧值放回缓存。
    if (keep && path) kept.put(path, data);
    show({ data, error: "", loading: false });
  }, [path, keep, show]);
  const clock = useMemo<ReadClock>(
    () => ({
      at: () => job.current.at,
      waiting: () => job.current.waiting,
      subscribe: (fn) => {
        const watchers = job.current.watchers;
        watchers.add(fn);
        return () => watchers.delete(fn);
      },
    }),
    [],
  );
  return useMemo(
    () => ({ ...result, replace, refresh, clock }),
    [result, replace, refresh, clock],
  );
}
export function useAction() {
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState("");
  return {
    busy,
    message,
    clear: () => setMessage(""),
    run: async (fn: () => Promise<void>) => {
      setBusy(true);
      setMessage("");
      try {
        await fn();
      } catch (e) {
        setMessage((e as Error).message);
      } finally {
        setBusy(false);
      }
    },
  };
}
