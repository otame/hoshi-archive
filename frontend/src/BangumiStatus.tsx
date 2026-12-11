import React, { useEffect, useState } from "react";
import { api, BANGUMI_LABELS, BangumiMark, Notice, useAction, useLoad } from "./ui";

// 已连接的 Bangumi 账号：收藏同步到了哪里、Plex 看完的集已经标了多少。
export default function BangumiStatus({
  revision,
  dirty,
  disabled = false,
}: {
  revision: number;
  dirty: boolean;
  disabled?: boolean;
}) {
  const [tick, refresh] = useState(0);
  const { data, error } = useLoad("/bangumi/status", tick + revision);
  const action = useAction();
  useEffect(() => {
    if (!data?.syncing) return;
    const timer = setTimeout(() => refresh((n) => n + 1), 1500);
    return () => clearTimeout(timer);
  }, [data]);
  // 后台同步完成后收藏数会变，海报墙也要跟着重新标。
  const synced = data?.synced || 0;
  useEffect(() => {
    if (synced) window.dispatchEvent(new Event("hoshi:bangumi-changed"));
  }, [synced]);
  if (!data) return error ? <Notice tone="error">{error}</Notice> : null;
  if (!data.configured) return null;
  const counts = (data.counts || {}) as Record<BangumiMark, number>;
  const summary = (Object.keys(BANGUMI_LABELS) as BangumiMark[])
    .filter((k) => counts[k])
    .map((k) => `${BANGUMI_LABELS[k]} ${counts[k]}`)
    .join(" · ");
  return (
    <div className="plex-index bangumi-index">
      <h3>收藏同步</h3>
      {data.account ? (
        <p>
          已连接 {data.account.nickname}（@{data.account.username}）
          {data.synced > 0 &&
            ` · 上次同步 ${new Date(data.synced * 1000).toLocaleString("zh-CN")}`}
          {summary && <> · 动画 {summary}</>}
        </p>
      ) : (
        <p>{data.syncing ? "正在读取 Bangumi 收藏…" : "保存令牌后会读取一次收藏。"}</p>
      )}
      {data.sync_watched && (
        <p>
          {data.plex
            ? `已在 Bangumi 标记 ${data.matched || 0} 集看过` +
              (data.pushed > 0
                ? `，最近一次 ${new Date(data.pushed * 1000).toLocaleString("zh-CN")}`
                : "")
            : "还没有连接 Plex，看完的集暂时无从得知。"}
        </p>
      )}
      <Notice tone={error || action.message || data.error ? "error" : "info"}>
        {error || action.message || data.error}
      </Notice>
      <button
        type="button"
        disabled={dirty || disabled || action.busy || data.syncing}
        title={dirty ? "先保存更改" : undefined}
        onClick={() =>
          action.run(async () => {
            await api("/bangumi/sync", "POST");
            refresh((n) => n + 1);
          })
        }
      >
        {data.syncing ? "正在同步…" : "立即同步收藏"}
      </button>
    </div>
  );
}
