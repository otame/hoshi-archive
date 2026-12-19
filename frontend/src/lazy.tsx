import { ComponentType, lazy, useEffect, useState } from "react";
import { safeSessionGet, safeSessionRemove, safeSessionSet } from "./lib/session";

/** 页面分包没能下载下来。多半是应用更新过：旧页面还在请求已经不存在的文件。 */
export class ChunkLoadError extends Error {
  constructor(cause: unknown) {
    super(
      "页面代码加载失败：" + (cause instanceof Error ? cause.message : String(cause)),
      { cause },
    );
    this.name = "ChunkLoadError";
  }
}

const RELOADED = "hoshi:chunk-reload";
// 自动刷新过以后这么久之内不再自动刷新。分包页面显示成功会提前清掉记号；
// 过了这段时间也重新允许，长时间开着的标签页遇到下一次更新时还能自动换新。
const RELOAD_PAUSE = 10 * 60 * 1000;

/** 分包加载失败后自动刷新一次，换成新版本；刷新后仍然失败就停下，交给错误页上的按钮。
 *  返回是否已经开始刷新。存不进 sessionStorage 时不自动刷新，免得反复刷新停不下来。 */
export function reloadOnce(): boolean {
  const last = Number(safeSessionGet(RELOADED));
  if (last && Math.abs(Date.now() - last) < RELOAD_PAUSE) return false;
  const now = String(Date.now());
  safeSessionSet(RELOADED, now);
  if (safeSessionGet(RELOADED) !== now) return false;
  location.reload();
  return true;
}

// 分包页面真正显示出来，说明这一版能用了；下次再遇到加载失败，可以重新自动刷新一次。
function pageShown() {
  safeSessionRemove(RELOADED);
}

const ignore = () => {};

/** 按需下载的页面模块。page() 从中取出页面组件（默认导出或具名导出都行），
 *  preload() 提前下载，失败不报错：真正打开页面时再由错误边界处理。 */
export function lazyModule<M>(load: () => Promise<M>) {
  let loaded: M | undefined;
  let request: Promise<M> | undefined;
  // 预加载和渲染共用同一次下载。失败的结果也留着：浏览器不会重新请求失败过的模块，
  // 打开页面时直接走「页面已更新」的处理。
  const fetchModule = () =>
    (request ??= load().then(
      (module) => (loaded = module),
      (error) => {
        throw new ChunkLoadError(error);
      },
    ));
  function page<P extends object>(pick: (module: M) => ComponentType<P>): ComponentType<P> {
    // 泛型 P 过不了 lazy() 对 ref 属性的推导，这里放宽成 any；对外的类型仍是 ComponentType<P>。
    // eslint-disable-next-line @typescript-eslint/no-explicit-any -- 见上一行
    const Lazy = lazy<ComponentType<any>>(() =>
      fetchModule().then((module) => ({ default: pick(module) })),
    );
    return function Page(props: P) {
      // 已经预加载好的直接渲染，不用再挂起一下闪出占位。挂载时定下来，之后不再换，免得页面状态被重置。
      const [Ready] = useState(() => (loaded === undefined ? undefined : pick(loaded)));
      useEffect(pageShown, []);
      return Ready ? <Ready {...props} /> : <Lazy {...props} />;
    };
  }
  return { page, preload: () => fetchModule().then(ignore, ignore) };
}

type Cancel = () => void;

function whenIdle(run: () => void): Cancel {
  if (typeof requestIdleCallback === "function") {
    const handle = requestIdleCallback(run, { timeout: 5000 });
    return () => cancelIdleCallback(handle);
  }
  // 不支持 requestIdleCallback 的浏览器：稍等一会儿再下载，避开首屏的请求。
  const handle = setTimeout(run, 1000);
  return () => clearTimeout(handle);
}

/** 首屏之后趁浏览器空闲，一个接一个地预加载；标签页在后台时不下载，切回前台再继续。
 *  返回取消函数。 */
export function preloadWhenIdle(tasks: (() => Promise<unknown>)[]): Cancel {
  let stopped = false;
  let cancel: Cancel = ignore;
  const step = (i: number) => {
    if (stopped || i >= tasks.length) return;
    if (document.hidden) {
      const shown = () => {
        if (document.hidden) return;
        document.removeEventListener("visibilitychange", shown);
        step(i);
      };
      document.addEventListener("visibilitychange", shown);
      cancel = () => document.removeEventListener("visibilitychange", shown);
      return;
    }
    cancel = whenIdle(() => {
      cancel = ignore;
      if (document.hidden) return step(i);
      const next = () => step(i + 1);
      tasks[i]().then(next, next);
    });
  };
  step(0);
  return () => {
    stopped = true;
    cancel();
  };
}
