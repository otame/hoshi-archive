import React, { useEffect, useState } from "react";
import { api, Data, Notice, useAction } from "./ui";
import { invalidateWallPages } from "./Wall";

function formatted(seconds: number) {
  return new Date(seconds * 1000).toLocaleString("zh-CN", { hour12: false });
}

export default function CatalogRefresh() {
  const [status, setStatus] = useState<Data | null>(null);
  const [draft, setDraft] = useState<string | null>(null);
  const [error, setError] = useState("");
  const action = useAction();
  useEffect(() => {
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    async function read() {
      try {
        const current = await api(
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
        timer = setTimeout(read, current.status === "running" ? 1200 : 15000);
      } catch (e) {
        if (!controller.signal.aborted) {
          setError((e as Error).message);
          timer = setTimeout(read, 10000);
        }
      }
    }
    read();
    return () => {
      controller.abort();
      clearTimeout(timer);
    };
  }, [status?.started]);
  const busy = status?.status === "running";
  return (
    <section className="panel settings-panel">
      <h2>Bangumi 海报墙更新</h2>
      <p className="muted">
        同步当年、上一年、下一年和已浏览的年份。首次浏览其他年份时会检查更新。
      </p>
      {status && (
        <>
          <form
            className="actions refresh-form"
            onSubmit={(event) => {
              event.preventDefault();
              if (draft === null) return;
              void action.run(async () => {
                setStatus(
                  await api("/catalog-refresh", "PUT", { days: Number(draft) }),
                );
                setDraft(null);
              });
            }}
          >
            <label>
              更新间隔（天）
              <input
                type="number"
                min={1}
                max={365}
                step={1}
                required
                value={draft ?? status.interval_days}
                onChange={(event) => setDraft(event.target.value)}
              />
            </label>
            <button type="submit" disabled={draft === null || action.busy}>
              保存间隔
            </button>
          </form>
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
          <button
            type="button"
            className="primary"
            disabled={action.busy || busy}
            onClick={() =>
              void action.run(async () => {
                invalidateWallPages();
                setStatus(await api("/catalog-refresh", "POST"));
              })
            }
          >
            {busy ? "更新中…" : "立即更新"}
          </button>
        </>
      )}
      <Notice tone={action.message || error ? "error" : "info"}>
        {action.message || error || (!status && "正在读取更新计划…")}
      </Notice>
    </section>
  );
}
