import { useEffect, useState } from "react";
import type { CatalogRefreshStatus } from "../api/types";
import { api } from "../api/client";
import { invalidateWallPages } from "../home/useWallPage";
import { pollTimeout } from "../lib/polling";

export function formatted(seconds: number) {
  return new Date(seconds * 1000).toLocaleString("zh-CN", { hour12: false });
}

// 海报墙缓存只在真的更新完一轮时清：上次完成时间变了，或者刚从「更新中」变回空闲。
// 记在模块里，来回切换页面不会因为又读到同一个完成时间而反复清。
let seenSuccess: number | null | undefined;
let seenRunning = false;
function noteRefresh(status: CatalogRefreshStatus) {
  const running = status.status === "running";
  const success = status.last_success ?? null;
  const finished = seenRunning && !running;
  const changed = seenSuccess !== undefined && success !== seenSuccess;
  if (finished || changed) invalidateWallPages();
  seenSuccess = success;
  seenRunning = running;
}

/** 海报墙年度目录的定时更新：读状态并轮询（更新中 1.2 秒一次，平时 15 秒一次）。 */
export function useCatalogRefresh() {
  const [status, setStatus] = useState<CatalogRefreshStatus | null>(null);
  const [error, setError] = useState("");
  useEffect(() => {
    const controller = new AbortController();
    let stop = () => {};
    async function read() {
      try {
        const current = await api<CatalogRefreshStatus>(
          "/catalog-refresh",
          "GET",
          undefined,
          controller.signal,
        );
        if (controller.signal.aborted) return;
        noteRefresh(current);
        setStatus(current);
        setError("");
        stop = pollTimeout(read, current.status === "running" ? 1200 : 15000);
      } catch (e) {
        if (!controller.signal.aborted) {
          setError((e as Error).message);
          stop = pollTimeout(read, 10000);
        }
      }
    }
    read();
    return () => {
      controller.abort();
      stop();
    };
  }, [status?.started]);
  /** 立即更新一轮；海报墙先清缓存，更新中翻页读到的就是新结果。 */
  async function refreshNow() {
    invalidateWallPages();
    const next = await api<CatalogRefreshStatus>("/catalog-refresh", "POST");
    noteRefresh(next);
    setStatus(next);
  }
  return { status, error, setStatus, refreshNow };
}

/** 同步状态一行：更新中写进度，平时写上次完成时间和下次计划。 */
export function CatalogRefreshState({ status }: { status: CatalogRefreshStatus }) {
  const busy = status.status === "running";
  return (
    <div className="refresh-status">
      <p aria-live="polite">
        {busy
          ? `正在更新 ${status.year} 年 · 已完成 ${status.completed} / ${status.total} 个年份`
          : status.error ||
            (status.last_success
              ? `上次更新完成于 ${formatted(status.last_success)}，共 ${status.total} 个年份`
              : "尚未执行定时更新")}
        {busy && status.page_total > 0
          ? ` · 已读取 ${status.page_read} / ${status.page_total} 条`
          : ""}
      </p>
      {!busy && (
        <p className="muted">
          {status.error ? "下次重试" : "下次更新"}　{formatted(status.next_run)}
        </p>
      )}
    </div>
  );
}

export type CatalogRefreshHook = ReturnType<typeof useCatalogRefresh>;
