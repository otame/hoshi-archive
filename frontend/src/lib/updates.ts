// 应用更新的共享状态：导航提示、设置页的「系统更新」和重启期间的遮罩都读这一份。
// 平时每半小时问一次；更新进行时每秒问一次；服务重启时改问 /api/health，连上以后再看结果。
import { useSyncExternalStore } from "react";
import { api } from "../api/client";
import type { UpdateInstall, UpdateJob, UpdateStatus } from "../api/types";
import { pollTimeout } from "./polling";

const IDLE_MS = 30 * 60_000;
const ACTIVE_MS = 1000;
const HEALTH_TIMEOUT_MS = 5000;

export type Updates = {
  status: UpdateStatus | null;
  /** 最近一次读取失败的原因。 */
  error: string;
  /** 正在换版本：服务断开、刚起来还在确认，或者正要刷新页面。 */
  restart: { since: number; version: string; reloading: boolean } | null;
};

let state: Updates = { status: null, error: "", restart: null };
// 这个页面的代码属于哪个版本：第一次读到的服务版本。换过版本后要刷新，前后端才一致。
let pageVersion = "";
let latest = 0;
let cancelTimer = () => {};
const listeners = new Set<() => void>();

function publish(next: Partial<Updates>) {
  state = { ...state, ...next };
  listeners.forEach((listener) => listener());
}

export function jobActive(job?: UpdateJob | null): boolean {
  return Boolean(job && job.phase !== "failed" && job.phase !== "cancelled");
}

const switching = (status: UpdateStatus) => status.confirming || status.job?.phase === "restarting";

function restartState(status: UpdateStatus | null): NonNullable<Updates["restart"]> {
  const version = status?.job?.version ?? status?.version ?? "";
  return state.restart ?? { since: Date.now(), version, reloading: false };
}

function accept(status: UpdateStatus) {
  pageVersion ||= status.version;
  if (switching(status)) publish({ status, error: "", restart: restartState(status) });
  else if (state.restart && status.version !== pageVersion) {
    // 新版本已经确认可用，或者确认失败换回了旧版本：换成对应的前端。回滚原因在刷新后弹出。
    // 只刷新看着这次重启的页面；别处发起的更新不打断这里正在填的内容。
    publish({ status, error: "", restart: { ...state.restart, reloading: true } });
    location.reload();
  } else publish({ status, error: "", restart: null });
}

async function healthy(): Promise<boolean> {
  try {
    const reply = await fetch("/api/health", {
      cache: "no-store",
      signal: AbortSignal.timeout(HEALTH_TIMEOUT_MS),
    });
    return reply.ok || reply.status === 401; // 要重新登录也说明服务已经起来了。
  } catch {
    return false;
  }
}

function schedule() {
  cancelTimer();
  if (!listeners.size || state.restart?.reloading) return;
  const active = state.restart || jobActive(state.status?.job);
  cancelTimer = pollTimeout(() => void refreshUpdates(), active ? ACTIVE_MS : IDLE_MS);
}

/** 发一次请求并采用它的结果；期间又发了新的请求时，旧的结果作废。 */
async function ask(request: () => Promise<UpdateStatus>): Promise<void> {
  const mine = ++latest;
  cancelTimer();
  try {
    const status = await request();
    if (mine === latest) accept(status);
  } finally {
    if (mine === latest) schedule();
  }
}

export async function refreshUpdates(): Promise<void> {
  if (state.restart && !(await healthy())) {
    publish({}); // 让遮罩更新等待时间。
    schedule();
    return;
  }
  const mine = latest + 1;
  try {
    await ask(() => api<UpdateStatus>("/updates"));
  } catch (error) {
    if (mine !== latest) return;
    // 更新做到一半突然连不上，就是服务开始重启了。
    const lost = state.restart || jobActive(state.status?.job);
    publish({ error: (error as Error).message, restart: lost ? restartState(state.status) : null });
    schedule();
  }
}

export const checkUpdates = () => ask(() => api<UpdateStatus>("/updates/check", "POST"));
export const installUpdate = (body: UpdateInstall) =>
  ask(() => api<UpdateStatus>("/updates/install", "POST", body));
export const cancelUpdate = () => ask(() => api<UpdateStatus>("/updates/cancel", "POST"));

function subscribe(listener: () => void) {
  listeners.add(listener);
  if (listeners.size === 1) void refreshUpdates();
  return () => {
    listeners.delete(listener);
    if (!listeners.size) cancelTimer();
  };
}

export function useUpdates(): Updates {
  return useSyncExternalStore(subscribe, () => state);
}

// ---- 看过没有：记在这台浏览器里 ----

function stored(key: string): string {
  try {
    return localStorage.getItem(key) ?? "";
  } catch {
    return ""; // 存储不可用（如隐私模式）时当作没看过。
  }
}

function store(key: string, value: string) {
  try {
    localStorage.setItem(key, value);
  } catch {
    // 同上：下次打开会再提示一次。
  }
}

const SEEN_VERSION = "hoshi-update-seen";
const SEEN_FAILURE = "hoshi-update-failure-seen";

export const versionSeen = (version: string) => stored(SEEN_VERSION) === version;
export function markVersionSeen(version: string) {
  if (versionSeen(version)) return;
  store(SEEN_VERSION, version);
  publish({});
}
export const failureSeen = (at: number) => stored(SEEN_FAILURE) === String(at);
export const markFailureSeen = (at: number) => store(SEEN_FAILURE, String(at));
