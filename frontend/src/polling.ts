import { useEffect, useState } from "react";

// 定时轮询只在页面可见时进行：标签页切到后台（document.hidden）就暂停，
// 切回来立刻补一次，再按原来的间隔重新计时。NAS 上每次读片单都要重新算下载进度、
// 片源和 Plex 就绪状态，没人看的标签页不该一直占着它。

/** 页面可见时每隔 intervalMs 调一次 fn；后台期间暂停，回到前台立刻调一次并重新计时。返回停止函数。 */
export function pollInterval(fn: () => void, intervalMs: number): () => void {
  let timer: ReturnType<typeof setInterval> | undefined;
  const start = () => {
    timer = setInterval(fn, intervalMs);
  };
  const pause = () => {
    clearInterval(timer);
    timer = undefined;
  };
  const changed = () => {
    if (document.hidden) pause();
    else if (timer === undefined) {
      fn();
      start();
    }
  };
  if (!document.hidden) start();
  document.addEventListener("visibilitychange", changed);
  return () => {
    pause();
    document.removeEventListener("visibilitychange", changed);
  };
}

/**
 * 页面可见时过 delayMs 调一次 fn，用于按结果决定下次间隔的 setTimeout 轮询链。
 * 后台期间不计时；回到前台时立刻调用。返回取消函数。
 */
export function pollTimeout(fn: () => void, delayMs: number): () => void {
  let timer: ReturnType<typeof setTimeout> | undefined;
  const pause = () => {
    clearTimeout(timer);
    timer = undefined;
  };
  const cancel = () => {
    pause();
    document.removeEventListener("visibilitychange", changed);
  };
  const fire = () => {
    cancel();
    fn();
  };
  function changed() {
    if (document.hidden) pause();
    else if (timer === undefined) fire();
  }
  if (!document.hidden) timer = setTimeout(fire, delayMs);
  document.addEventListener("visibilitychange", changed);
  return cancel;
}

/**
 * 轮询计数：页面可见时每隔 intervalMs 加一，交给 useLoad 的 tick 触发刷新。
 * enabled 为 false 时不计数；restartOn 变化时重新计时。
 * useLoad 自己保证还在等的请求不会被下一次轮询丢掉。
 */
export function usePollTick(
  intervalMs: number,
  { enabled = true, restartOn }: { enabled?: boolean; restartOn?: unknown } = {},
): number {
  const [tick, setTick] = useState(0);
  useEffect(() => {
    if (!enabled) return;
    return pollInterval(() => setTick((n) => n + 1), intervalMs);
  }, [intervalMs, enabled, restartOn]);
  return tick;
}
