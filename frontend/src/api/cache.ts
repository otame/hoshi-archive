import { api } from "./client";

// 读过的 GET 结果留在内存里：再用到时先把上次的画出来，同时在后台换成新的。
// 片单和作品页的数据（api/load.ts）、海报墙的各页（home/useWallPage.ts）、作品主视觉（work/artwork.tsx）
// 各开一份，规则只有这里的一套：
// - 淘汰：每份最多留 max 条，最久没更新的先走。多旧的还能拿来画由读的一方说（peek 的 maxAge）。
// - 作废：只有 drop() 一条路。应用里哪些改动事件让这一份不再可信，开的时候用 staleOn 登记；
//   作废时还在路上的请求不再算数，回来的结果不会被记下。
// - 同一个地址同时只问一次：正在读时接上那次请求。

interface Entry<T> {
  data?: T;
  at: number;
  pending?: Promise<T>;
  reuseMs?: number;
}

export interface AskOptions<T> {
  /** 不接正在路上的请求，重新问一遍；原来那次的结果不再记下。 */
  fresh?: boolean;
  /** 预取的结果在这段时间内可以直接复用；显式刷新仍然重读。 */
  reuseMs?: number;
  /** 怎么读，默认是这个地址的 GET。 */
  read?: () => Promise<T>;
  /** 读到的结果要不要留：不给就都留。 */
  keep?: (data: T) => boolean;
  /** 读取失败时，这个错误是不是说明留着的结果也不可信了：是就一并清掉，默认留着。 */
  gone?: (error: unknown) => boolean;
}

export function keepCache<T>({
  max,
  staleOn = [],
  onStale,
}: {
  max: number;
  /** 这些事件一来，整份作废。 */
  staleOn?: string[];
  /** 被事件作废之后还要做的事（比如让眼前的页面重读）。 */
  onStale?: () => void;
}) {
  const entries = new Map<string, Entry<T>>();

  /** 留着的结果和它读到的时刻；没有、或者比 maxAge 更旧的不给。 */
  function peek(key: string, maxAge = Infinity): { data: T; at: number } | undefined {
    const entry = entries.get(key);
    if (!entry || entry.data === undefined || Date.now() - entry.at >= maxAge) return undefined;
    return { data: entry.data, at: entry.at };
  }

  /** 记下一份结果（刚读到的，或者写接口返回的最新状态）。还在路上的旧请求晚到也不会把它盖掉。 */
  function put(key: string, data: T, reuseMs = 0) {
    entries.delete(key);
    entries.set(key, { data, at: Date.now(), reuseMs });
    while (entries.size > max) entries.delete(entries.keys().next().value!);
  }

  /** 作废：不给参数整份清掉，给地址清那一条，给函数清它说「是」的。 */
  function drop(which?: string | ((key: string) => boolean)) {
    if (which === undefined) entries.clear();
    else if (typeof which === "string") entries.delete(which);
    else for (const key of [...entries.keys()]) if (which(key)) entries.delete(key);
  }

  /** 就地改留着的结果，读到的时刻不变；change 返回 undefined 的清掉。改之前发出的请求不再算数。 */
  function revise(change: (data: T, key: string) => T | undefined) {
    for (const [key, entry] of [...entries]) {
      const data = entry.data === undefined ? undefined : change(entry.data, key);
      if (data === undefined) entries.delete(key);
      else entries.set(key, { data, at: entry.at });
    }
  }

  /** 读 key，同一个 key 正在读时接上那次请求。读到的结果记下来；
   *  途中这一条被作废、被改写或被更新的请求顶替，就不记。 */
  function ask(key: string, { fresh = false, reuseMs = 0, read, keep, gone }: AskOptions<T> = {}): Promise<T> {
    const entry = entries.get(key);
    if (entry?.pending && !fresh) return entry.pending;
    if (!fresh && entry?.reuseMs && entry.data !== undefined && Date.now() - entry.at < entry.reuseMs)
      return Promise.resolve(entry.data);
    const current = () => entries.get(key)?.pending === pending;
    // 没有结果可留的那一条不占位置。
    const settle = () => {
      const now = entries.get(key)!;
      if (now.data === undefined) entries.delete(key);
      else entries.set(key, { data: now.data, at: now.at });
    };
    const pending: Promise<T> = (read ? read() : api<T>(key)).then(
      (data) => {
        if (current()) {
          if (!keep || keep(data)) put(key, data, reuseMs);
          else if (current()) settle();
        }
        return data;
      },
      (error) => {
        if (current()) {
          if (gone?.(error)) entries.delete(key);
          else settle();
        }
        throw error;
      },
    );
    entries.set(key, { ...(entry || { at: 0 }), pending, reuseMs });
    return pending;
  }

  for (const name of staleOn)
    addEventListener(name, () => {
      drop();
      onStale?.();
    });

  const dropPrefetched = () => drop((key) => !!entries.get(key)?.reuseMs);
  return { peek, put, drop, dropPrefetched, revise, ask };
}
