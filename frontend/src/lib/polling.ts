import { useEffect, useRef, useState } from "react";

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
 * 每数一次页面就重画一次，只留给本来就只在有事时才开的轮询；常开的用 usePolling。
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

// ---- 跟着页面状态走的定时刷新 ----
//
// 常开的轮询不必一直按同一个间隔问。页面上有事情在自己往下走（在下载、在整理、排着队）时
// 按原来的间隔盯着；都停着就退到 RESTING_MS 问一次；标签页在后台时不问，切回来马上问。
// 「刚有动静」的一小段时间也照快的间隔问，操作的结果多半要过一会儿才在数据里露面。算动静的有：
// 打开页面或切回前台、应用自己的改动事件（马上各读一次）、写接口成功（过 SOON_MS 补读一次）、
// 以及读回来的数据和手上的不一样（useLoad 会来说）。

/** 都停着时多久问一次。 */
export const RESTING_MS = 20_000;
/** 刚有动静之后，照快的间隔再盯这么久。 */
const WATCH_MS = 20_000;
/** 数据说还有事在走，可这么久什么都没动（没人做种的下载、Plex 一直扫不到）：多半卡住了，先按停着的间隔问。 */
const STALLED_MS = 5 * 60_000;
/** 写接口成功后过这么久补读一次：页面自己通常已经马上重读过，这一次等的是后台随后的变化。 */
const SOON_MS = 1_000;

type Stir = "now" | "soon" | "pace";
let moved = Date.now();
const pollers = new Set<(how: Stir) => void>();
function stir(how: Stir) {
  moved = Date.now();
  pollers.forEach((poke) => poke(how));
}
for (const name of [
  "hoshi:tracking-changed",
  "hoshi:settings-changed",
  "hoshi:bangumi-changed",
  "plex-library-changed",
])
  addEventListener(name, () => stir("now"));
// api() 每次写成功都会发这个事件（见 api/client.ts）。
addEventListener("hoshi:written", () => stir("soon"));

/** 手上的数据刚变过：正按慢间隔等着的轮询改回快的。 */
export function dataMoved() {
  stir("pace");
}

/**
 * 页面可见时定时调 read（通常是 useLoad 的 refresh）。active 是页面从自己的数据里看出来的
 * 「还有事在走」：是的话每 fastMs 一次，否则每 slowMs 一次；其余规则见上面的说明。
 * read 换了（比如换了地址）就重新计时，所以要传稳定的函数。
 */
export function usePolling(
  read: () => void,
  {
    fastMs,
    slowMs = RESTING_MS,
    active,
    enabled = true,
  }: { fastMs: number; slowMs?: number; active: boolean; enabled?: boolean },
) {
  // 间隔和 active 放在 ref 里：它们变了不重新计时（否则已经定好的那一次会被推后），
  // 下一次定时照新的算；只有刚看出有事在走时，才把正按慢间隔等着的那一次提前。
  const pace = useRef({ fastMs, slowMs, active });
  const hurry = useRef<() => void>(undefined);
  useEffect(() => {
    pace.current = { fastMs, slowMs, active };
    if (active) hurry.current?.();
  }, [fastMs, slowMs, active]);
  useEffect(() => {
    if (!enabled) return;
    // 刚打开的页面先按快的间隔看一阵。
    moved = Date.now();
    let timer: ReturnType<typeof setTimeout> | undefined;
    let due = 0;
    const gap = () => {
      const { fastMs, slowMs, active } = pace.current;
      const calm = Date.now() - moved;
      return calm < WATCH_MS || (active && calm < STALLED_MS) ? fastMs : slowMs;
    };
    const arm = (delay = gap()) => {
      clearTimeout(timer);
      due = Date.now() + delay;
      timer = setTimeout(beat, delay);
    };
    const beat = () => {
      arm();
      read();
    };
    // 只往前提：已经定好的那一次更近就不动它。
    const sooner = () => {
      if (timer !== undefined && Date.now() + gap() < due) arm();
    };
    const poke = (how: Stir) => {
      if (document.hidden) return;
      if (how === "now") beat();
      // 从最后一次写算起：连着写几次时，早先定好的那一次多半还看不到结果。
      else if (how === "soon") arm(Math.min(SOON_MS, pace.current.fastMs));
      else sooner();
    };
    const seen = () => {
      if (document.hidden) {
        clearTimeout(timer);
        timer = undefined;
      } else if (timer === undefined) {
        moved = Date.now();
        beat();
      }
    };
    if (!document.hidden) arm();
    hurry.current = sooner;
    pollers.add(poke);
    document.addEventListener("visibilitychange", seen);
    return () => {
      clearTimeout(timer);
      hurry.current = undefined;
      pollers.delete(poke);
      document.removeEventListener("visibilitychange", seen);
    };
  }, [read, enabled]);
}
