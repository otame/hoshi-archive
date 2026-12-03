import React, { useEffect, useState } from "react";
import { api, Notice, PlexSection, useAction, useLoad } from "./ui";

export default function PlexStatus({
  revision,
  dirty,
  disabled = false,
  urlChanged = false,
  sectionTiers = {},
  onChangeSectionTiers,
}: {
  revision: number;
  dirty: boolean;
  disabled?: boolean;
  urlChanged?: boolean;
  sectionTiers?: Record<string, string>;
  onChangeSectionTiers?: (next: Record<string, string>) => void;
}) {
  const [tick, refresh] = useState(0);
  const { data, error } = useLoad("/plex/status", tick + revision);
  const action = useAction();
  useEffect(() => {
    if (!data?.syncing) return;
    const timer = setTimeout(() => refresh(n => n + 1), 1200);
    return () => clearTimeout(timer);
  }, [data]);
  if (!data || data.state === "unconfigured") return <Notice tone="error">{error}</Notice>;
  const sections: PlexSection[] = Array.isArray(data.sections) ? data.sections : [];
  const sectionsLocked = disabled || urlChanged || action.busy || Boolean(data.syncing);

  function setSectionTier(key: string, tier: string) {
    if (!onChangeSectionTiers || sectionsLocked) return;
    const next = { ...sectionTiers };
    if (tier === "auto") {
      delete next[key];
    } else {
      next[key] = tier;
    }
    onChangeSectionTiers(next);
  }

  return (
    <div className="plex-index">
      <h3>媒体库索引</h3>
      {data.updated > 0 && (
        <p>
          上次同步 {new Date(data.updated * 1000).toLocaleString("zh-CN")} ·{" "}
          {data.counts.works} 部作品 · {data.counts.episodes} 集剧集
        </p>
      )}
      <Notice tone={error || action.message || data.state === "error" ? "error" : "info"}>
        {error || action.message || data.message}
      </Notice>
      <button
        type="button"
        disabled={dirty || disabled || action.busy || data.syncing}
        onClick={() =>
          action.run(async () => {
            await api("/plex/sync", "POST");
            window.dispatchEvent(new Event("plex-library-changed"));
            refresh(n => n + 1);
          })
        }
      >
        {data.syncing ? "正在同步…" : "同步 Plex 媒体库"}
      </button>
      {sections.length > 0 && onChangeSectionTiers && (
        <div className="plex-sections" aria-label="Plex 媒体库片源规则">
          <div className="plex-sections-head">
            <h4>媒体库默认片源</h4>
            <p>
              {urlChanged
                ? "检测到 Plex 服务器地址变更，请先保存并重新同步，再配置新服务器的媒体库规则。"
                : "默认按路径、压制组和媒体流特征自动区分（MKV 外挂字幕 / 无损音轨 → BD；MP4 内嵌 / MKV 内封 AAC → WEB）。若按库分开放置，可直接指定，保存后立即生效。"}
            </p>
          </div>
          <ul className="plex-section-list">
            {sections.map((sec) => {
              const current =
                sectionTiers[sec.key] === "bd" || sectionTiers[sec.key] === "web"
                  ? sectionTiers[sec.key]
                  : "auto";
              return (
                <li key={sec.key} className="plex-section-row">
                  <div className="plex-section-meta">
                    <strong>
                      {sec.title}
                      <span className="plex-section-kind">
                        {sec.type === "movie" ? "电影库" : "剧集库"}
                      </span>
                    </strong>
                    {sec.locations && sec.locations.length > 0 && (
                      <small>{sec.locations.join(" · ")}</small>
                    )}
                  </div>
                  <select
                    aria-label={`${sec.title} 默认片源`}
                    value={current}
                    disabled={sectionsLocked}
                    onChange={(e) => setSectionTier(sec.key, e.target.value)}
                  >
                    <option value="auto">自动识别</option>
                    <option value="bd">默认 BD（压制源）</option>
                    <option value="web">默认 WEB（网源）</option>
                  </select>
                </li>
              );
            })}
          </ul>
        </div>
      )}
    </div>
  );
}
