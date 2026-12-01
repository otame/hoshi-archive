import React, { useEffect, useState } from "react";
import { api, Notice, useAction, useLoad } from "./ui";

export default function PlexStatus({ revision, dirty }: { revision: number; dirty: boolean }) {
  const [tick, refresh] = useState(0);
  const { data, error } = useLoad("/plex/status", tick + revision);
  const action = useAction();
  useEffect(() => {
    if (!data?.syncing) return;
    const timer = setTimeout(() => refresh(n => n + 1), 1200);
    return () => clearTimeout(timer);
  }, [data]);
  if (!data || data.state === "unconfigured") return <Notice tone="error">{error}</Notice>;
  return (
    <div className="plex-index">
      <h3>媒体库索引</h3>
      {data.updated > 0 && <p>上次同步 {new Date(data.updated * 1000).toLocaleString("zh-CN")} · {data.counts.works} 部作品 · {data.counts.episodes} 集剧集</p>}
      <Notice tone={error || action.message || data.state === "error" ? "error" : "info"}>
        {error || action.message || data.message}
      </Notice>
      <button type="button" disabled={dirty || action.busy || data.syncing}
        onClick={() => action.run(async () => {
          await api("/plex/sync", "POST");
          window.dispatchEvent(new Event("plex-library-changed"));
          refresh(n => n + 1);
        })}>{data.syncing ? "正在同步…" : "同步 Plex 媒体库"}</button>
    </div>
  );
}
