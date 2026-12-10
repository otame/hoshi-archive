import React, { useEffect, useState } from "react";
import type { CatalogRefreshStatus } from "./api/types";
import { api, Notice, useAction } from "./ui";
import { invalidateWallPages } from "./Wall";
import { pollTimeout } from "./polling";

function formatted(seconds: number) {
  return new Date(seconds * 1000).toLocaleString("zh-CN", { hour12: false });
}

export default function CatalogRefresh() {
  const [status, setStatus] = useState<CatalogRefreshStatus | null>(null);
  const [draft, setDraft] = useState<string | null>(null);
  const [error, setError] = useState("");
  const action = useAction();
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
        setStatus(current);
        setError("");
        if (current.status === "running" || current.last_success)
          invalidateWallPages();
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
  const busy = status?.status === "running";
  return (
    <section className="panel settings-panel">
      <header className="settings-head">
        <div>
          <h2>Bangumi 海报墙更新</h2>
          <small>
            同步当年、上一年、下一年和已浏览的年份。首次浏览其他年份时会检查更新。
          </small>
        </div>
      </header>
      {status && (
        <>
          <div className="settings-fields">
            <form
              className="settings-field refresh-form"
              onSubmit={(event) => {
                event.preventDefault();
                if (draft === null) return;
                void action.run(async () => {
                  setStatus(
                    await api<CatalogRefreshStatus>("/catalog-refresh", "PUT", { days: Number(draft) }),
                  );
                  setDraft(null);
                });
              }}
            >
              <label htmlFor="setting-catalog-interval">更新间隔（天）</label>
              <div className="settings-entry refresh-entry">
                <input
                  id="setting-catalog-interval"
                  type="number"
                  min={1}
                  max={365}
                  step={1}
                  required
                  value={draft ?? status.interval_days}
                  onChange={(event) => setDraft(event.target.value)}
                />
                <button type="submit" disabled={draft === null || action.busy}>
                  保存间隔
                </button>
              </div>
            </form>
            <div className="settings-field">
              <span className="settings-field-label">同步状态</span>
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
                    {status.error ? "下次重试" : "下次更新"}　
                    {formatted(status.next_run)}
                  </p>
                )}
              </div>
            </div>
          </div>
          <div className="settings-test">
            <button
              type="button"
              className="primary"
              disabled={action.busy || busy}
              onClick={() =>
                void action.run(async () => {
                  invalidateWallPages();
                  setStatus(await api<CatalogRefreshStatus>("/catalog-refresh", "POST"));
                })
              }
            >
              {busy ? "更新中…" : "立即更新"}
            </button>
          </div>
        </>
      )}
      <Notice tone={action.message || error ? "error" : "info"}>
        {action.message || error || (!status && "正在读取更新计划…")}
      </Notice>
    </section>
  );
}
