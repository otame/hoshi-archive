import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { api, ApiError, type Data } from "./client";

// 详情页读到的数据留在内存里：再次打开同一部作品先画出上次的结果，同时在后台刷新；
// 条目页认出作品时也借它预取作品页的数据，跳过去时请求已经在路上。
const KEEP_MS = 10 * 60_000;
const KEEP_MAX = 60;
const kept = new Map<string, { data?: unknown; at?: number; pending?: Promise<unknown> }>();
function remember(path: string, data: unknown) {
  kept.delete(path);
  kept.set(path, { data, at: Date.now() });
  while (kept.size > KEEP_MAX) kept.delete(kept.keys().next().value!);
}
// 收藏、确认对照、改片源之后，留着的旧结果都不再可信。
addEventListener("hoshi:tracking-changed", () => kept.clear());

/** 读一个 GET 接口并把结果留在内存里；同一路径正在读时接上那次请求，fresh 时重新问。
 *  T 是响应类型（见 api/types.ts），没给时退回宽松的 Data。 */
export function keptGet<T = Data>(path: string, fresh = false): Promise<T> {
  const entry = kept.get(path) || {};
  if (entry.pending && !fresh) return entry.pending as Promise<T>;
  const pending: Promise<unknown> = api<unknown>(path).then(
    (data) => {
      if (kept.get(path)?.pending === pending) remember(path, data);
      return data;
    },
    (error) => {
      const now = kept.get(path);
      // 服务端答了「不行」（比如片单已经删掉），上次的结果就不可信了；只是没连上的话先留着。
      if (now?.pending === pending) {
        if (error instanceof ApiError) kept.delete(path);
        else kept.set(path, { data: now.data, at: now.at });
      }
      throw error;
    },
  );
  kept.set(path, { ...entry, pending });
  return pending as Promise<T>;
}

export function prefetch(path: string) {
  keptGet(path).catch(() => {});
}

/** 这个路径上的东西已经删掉了：留着的旧结果不要再画出来。 */
export function forgetKept(path: string) {
  kept.delete(path);
}

function peekKept<T>(path: string): { data: T | null; at: number } {
  const entry = kept.get(path);
  const at = entry?.at || 0;
  return entry?.data && Date.now() - at < KEEP_MS ? { data: entry.data as T, at } : { data: null, at: 0 };
}

/** 读取并在 tick 变化时刷新一个 GET 接口。T 是响应类型（见 api/types.ts），
 *  没给时退回宽松的 Data。
 *  `keep`：先用内存里上次的结果画出来，再在后台刷新（见 keptGet）。
 *  返回的 `at` 是手上这份数据最近一次读到的时刻（毫秒），还没有数据时为 0；服务端答「没有变化」
 *  （304）也算读到了，所以要判断读取是否迟到看它，不要看响应体里的时间。 */
export function useLoad<T = Data>(path: string, tick = 0, keep = false) {
  const [result, setResult] = useState<{
    data: T | null;
    at: number;
    error: string;
    loading: boolean;
  }>(() => ({
    ...(keep && path ? peekKept<T>(path) : { data: null, at: 0 }),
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
  }>({ path: "", again: false, controller: null, data: result.data, at: result.at });
  useEffect(() => {
    const current = job.current;
    return () => {
      current.controller?.abort();
      current.controller = null;
      current.path = "";
    };
  }, []);
  useEffect(() => {
    const current = job.current;
    const refreshing = !!path && current.path === path;
    if (refreshing && current.controller) {
      current.again = true;
      return;
    }
    current.controller?.abort();
    current.controller = null;
    current.path = path;
    if (!refreshing)
      Object.assign(current, keep && path ? peekKept<T>(path) : { data: null, at: 0 });
    if (!path) {
      setResult({ data: null, at: 0, error: "", loading: false });
      return;
    }
    if (refreshing) setResult((old) => ({ ...old, loading: true }));
    else setResult({ data: current.data, at: current.at, error: "", loading: true });
    let loaded = false;
    const read = () => {
      const controller = new AbortController();
      current.controller = controller;
      current.again = false;
      const mine = () => current.controller === controller;
      // 第一次读可以接上已经在路上的预取；刷新必须重新问一遍。
      (keep
        ? keptGet<T>(path, refreshing || loaded)
        : api<T>(path, "GET", undefined, controller.signal)
      )
        .then((data) => {
          if (!mine()) return;
          current.data = data;
          current.at = Date.now();
          setResult({ data, at: current.at, error: "", loading: false });
        })
        .catch((e) => {
          if (!mine()) return;
          // Keep what is on screen when a refresh fails: forms and search results in
          // the page would otherwise be lost to a single dropped request.
          // 先画出来的旧结果（keep）只在没连上时留着：服务端答了「没有」，就不该再摆着它。
          const stays = refreshing || loaded || (keep && !(e instanceof ApiError));
          if (!stays) Object.assign(current, { data: null, at: 0 });
          setResult({ data: current.data, at: current.at, error: e.message, loading: false });
        })
        .finally(() => {
          if (!mine()) return;
          loaded = true;
          current.controller = null;
          if (current.again) read();
        });
    };
    read();
  }, [path, tick, keep]);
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
    current.data = data;
    current.at = Date.now();
    // 同时移除 pending，写入前的 keptGet 即使晚到也不能把旧值放回缓存。
    if (keep && path) remember(path, data);
    setResult({ data, at: current.at, error: "", loading: false });
  }, [path, keep]);
  return useMemo(() => ({ ...result, replace }), [result, replace]);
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
